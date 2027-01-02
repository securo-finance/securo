import { useState, useMemo, useEffect, useEffectEvent, useRef } from 'react'
import { useRegisterPageChatContext } from '@/lib/page-chat-context'
import { getAccountName } from '@/lib/account-utils'
import { AccountIcon } from '@/components/account-icon'
import { currentMonth, monthRange, monthFromRange } from '@/lib/month-utils'
import { loadRange, saveRange } from '@/lib/remembered-range'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { PaybackBadge } from '@/components/payback-badge'
import { useDisplayLocale, useDateLocale } from '@/hooks/use-display-locale'
import { useQuery, useMutation, useMutationState, useQueryClient } from '@tanstack/react-query'
import { transactions, categories as categoriesApi, categoryGroups as categoryGroupsApi, accounts as accountsApi, recurring, payees as payeesApi, admin, groups as groupsApi, rules as rulesApi, reconciliation as reconciliationApi } from '@/lib/api'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuPortal,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from '@/components/ui/context-menu'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Skeleton } from '@/components/ui/skeleton'
import { AlertTriangle, ArrowLeftRight, ArrowUp, ArrowDown, Check, CheckCheck, CircleDashed, Clock, Coins, HelpCircle, Info, Paperclip, Repeat, TagIcon, Trash2, Users, X, EyeClosed, ChartNoAxesColumn, Flag, SlidersHorizontal, Receipt, Undo2 } from 'lucide-react'
import type { Transaction, Rule, InstallmentSeriesInput, TransactionApplyScope, TransactionEditPayload, ReconciliationSuggestion, ReimbursementFilter } from '@/types'
import { RuleDialog, type RuleDialogInitialData } from '@/components/rule-dialog'
import { TransactionFlagMarker } from '@/components/transaction-flag-marker'
import { flagFilterToParam, parseFlagFilter, type FlagFilter } from '@/lib/transaction-flag'
import { PageHeader } from '@/components/page-header'
import { calculateRangeSelection } from '@/lib/selection-utils'
import { TransactionCategoryIcon, TransactionCategoryLabel } from '@/components/category-lines-display'
import { CategorySelect } from '@/components/category-select'
import { CategoryPicker } from '@/components/category-picker'
import { TransactionDialog, type SaveAction, type TransactionSavePayload } from '@/components/transaction-dialog'
import { PostTodayButton } from '@/components/post-today-button'
import { extractApiError } from '@/lib/api-errors'
import { refreshTransactionsView } from '@/lib/transactions-refresh'
import { TransactionsColumnPicker } from '@/components/transactions-column-picker'
import { TransactionsPageActions } from '@/components/transactions-page-actions'
import { Hint } from '@/components/ui/tooltip'
import { MobileBulkSelectionActions } from '@/components/mobile-bulk-selection-actions'
import { type ColumnDef, type ColumnId, useTransactionsGridState } from '@/components/transactions-grid-columns'
import { TransferDialog } from '@/components/transfer-dialog'
import { ReceiptScanDialog } from '@/components/receipt-scan-dialog'
import { useDocumentAiStatus } from '@/hooks/use-document-extraction'
import { MakeRecurringDialog } from '@/components/make-recurring-dialog'
import { useSidebarState } from '@/contexts/sidebar-state-context'
import { cn } from '@/lib/utils'
import { LinkTransferDialog } from '@/components/link-transfer-dialog'
import { ReimbursementDialog, type ReimbursementDialogMode } from '@/components/reimbursement-dialog'
import { ReimbursementAmountNote, ReimbursementBadge } from '@/components/reimbursement-display'
import { AssetIncomeLinkDialog, AssetLinkChip } from '@/components/asset-income'
import { canLinkAsPayout, isUnlinkedPayout } from '@/lib/asset-payout'
import { isFullyAllocatedReimbursement, parseReimbursementFilter } from '@/lib/reimbursements'
import { BulkAssetLinkDialog } from '@/components/bulk-asset-link-dialog'
import { BulkAddToGroupDialog, type BulkAddToGroupSubmission } from '@/components/bulk-add-to-group-dialog'
import { TransactionsFilterBar } from '@/components/transactions-filter-bar'
import { TransactionCalendarView } from '@/components/transaction-calendar-view'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useIsMobile } from '@/hooks/use-mobile'
import { useCreateTransaction } from '@/hooks/use-create-transaction'
import { MobileTransactionRow } from '@/components/mobile-transaction-row'
import { MobileTransferRow } from '@/components/mobile-transfer-row'
import { MobileDayGroup } from '@/components/mobile-day-group'
import { MOBILE_LIST_CARD } from '@/lib/mobile-list-card'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import { isTransferTransaction } from '@/lib/transaction-transfer'
import { readCalendarDateBasis } from '@/lib/transaction-calendar'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { listDate } from '@/lib/list-date'

type TransactionUpdatePayload = TransactionEditPayload & {
  apply_to_transfer_pair?: boolean
  apply_to?: TransactionApplyScope
}

type PendingTransferCategoryUpdate = {
  id: string
  data: TransactionUpdatePayload
}

function parseHashtags(notes: string | null): string[] {
  if (!notes) return []
  const matches = notes.match(/#[\w\u00C0-\u017E-]+/g)
  return matches ?? []
}

const HIDE_IGNORED_STORAGE_KEY = 'securo.transactions.hideIgnored'
const MARK_READ_KEY = ['transactions', 'markRead']

export default function TransactionsPage() {
  const { t, i18n } = useTranslation()
  const { collapsed: sidebarCollapsed } = useSidebarState()
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const isMobile = useIsMobile()
  const { user } = useAuth()
  const { activeAccountIds } = useCollectionFilter()
  const { current: currentWorkspace, canWrite, hasModule } = useWorkspace()
  // Adding to a group and creating a rule call those modules' routes, which
  // answer 404 when the module is off, so the actions are not offered then.
  const groupsOn = hasModule('split_groups')
  const rulesOn = hasModule('rules')
  // Same for "Make recurring", which saves through the recurring routes.
  const recurringOn = hasModule('recurring')
  const assetsOn = hasModule('assets')
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const [limit, setLimit] = useState<number>(() => {
    try {
      const stored = localStorage.getItem('securo.transactions.pageSize')
      return stored ? Number(stored) : 20
    } catch {
      return 20
    }
  })
  const [filterAccountIds, setFilterAccountIds] = useState<string[]>(() => {
    const initial = searchParams.get('account_id')
    return initial ? initial.split(',') : []
  })
  const [filterLinkedCardIds, setFilterLinkedCardIds] = useState<string[]>(() => {
    const initial = searchParams.get('linked_card_id')
    return initial ? initial.split(',') : []
  })
  const [filterCategoryIds, setFilterCategoryIds] = useState<string[]>(() => {
    const initial = searchParams.get('category_id')
    return initial ? [initial] : []
  })
  const [filterUncategorized, setFilterUncategorized] = useState<boolean>(false)
  const [filterFlag, setFilterFlag] = useState<FlagFilter>(() => parseFlagFilter(searchParams.get('flagged')))
  // Seed the date range from the URL, else the range last used on this page
  // (issue #1053), else the current month. Done in the initializer so it
  // survives effect re-runs (e.g. React StrictMode's double-invoke in
  // development).
  const [initialRange] = useState(() => {
    const f = searchParams.get('from')
    const t = searchParams.get('to')
    if (f || t) return { from: f ?? '', to: t ?? '', restore: null }
    const usual = loadRange('transactions') ?? monthRange(currentMonth())
    // A flag is something to come back to, often from months ago: the
    // flagged views open on the whole history, not the current month.
    // The review queue holds whatever arrived unread, and an import early in
    // the month usually brings last month's rows: it opens on every date too.
    if (
      parseFlagFilter(searchParams.get('flagged')) ||
      searchParams.get('unread_only') === 'true'
    ) {
      return { from: '', to: '', restore: usual }
    }
    return { ...usual, restore: null }
  })
  const [filterFrom, setFilterFrom] = useState<string>(initialRange.from)
  const [filterTo, setFilterTo] = useState<string>(initialRange.to)
  // The range in place before a whole-history view (flags, review queue)
  // cleared it, to put back when the last of them is turned off.
  // A link that opens straight on one of those views has no range of its own
  // to put back: leaving it lands on the range the page opens with otherwise.
  const rangeBeforeAllDatesRef = useRef<{ from: string; to: string } | null>(
    initialRange.restore,
  )
  // Month reflected by the stepper: the active range when it spans exactly one
  // full month, otherwise the current month (custom ranges still navigable).
  const steppedMonth = monthFromRange(filterFrom, filterTo) ?? currentMonth()
  const handleMonthChange = (ym: string) => {
    const { from, to } = monthRange(ym)
    setFilterFrom(from)
    setFilterTo(to)
    setPage(1)
  }
  const [searchInput, setSearchInput] = useState(() => searchParams.get('q') ?? '')
  const [searchQuery, setSearchQuery] = useState(() => searchParams.get('q') ?? '')
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingTx, setEditingTx] = useState<Transaction | null>(null)
  const editorReturnFocus = useRef<HTMLButtonElement | null>(null)
  const [pendingTransferCategoryUpdate, setPendingTransferCategoryUpdate] =
    useState<PendingTransferCategoryUpdate | null>(null)
  const [viewMode, setViewMode] = useState<'list' | 'calendar'>(() => (
    searchParams.get('view') === 'calendar' ? 'calendar' : 'list'
  ))
  const [calendarSelectedDate, setCalendarSelectedDate] = useState<string>(() => searchParams.get('day') ?? '')
  const [calendarDateBasis, setCalendarDateBasis] = useState(readCalendarDateBasis)
  const [filterPayee, setFilterPayee] = useState<string>(searchParams.get('payee_id') ?? '')
  const [filterGroupId, setFilterGroupId] = useState<string>(searchParams.get('group_id') ?? '')
  const [filterType, setFilterType] = useState<string>(searchParams.get('type') ?? '')
  const [filterStatus, setFilterStatus] = useState<string>(searchParams.get('status') ?? '')
  // "Only unpaid" narrows the ledger to the rows the user still has to settle
  // (issue #15). Kept in the URL so a link shows the same list.
  const [filterUnpaid, setFilterUnpaid] = useState<boolean>(
    searchParams.get('unpaid') === '1',
  )
  const [filterReimbursement, setFilterReimbursement] = useState<ReimbursementFilter | ''>(
    () => parseReimbursementFilter(searchParams.get('reimbursement')),
  )
  // Hiding ignored rows is a reading preference, not a query someone re-picks
  // every visit, so it outlives the page the way page size and columns do. The
  // URL still wins when present, so a shared link shows what its sender saw.
  const [hideIgnored, setHideIgnored] = useState<boolean>(() => {
    const fromUrl = searchParams.get('hide_ignored')
    if (fromUrl !== null) return fromUrl === 'true'
    try {
      return localStorage.getItem(HIDE_IGNORED_STORAGE_KEY) === 'true'
    } catch {
      return false
    }
  })
  // The review queue of issue #636: show only rows nobody has reviewed yet.
  // It lives in the URL and not in localStorage because it is a work list
  // someone turns on for a reconciliation pass and turns off after.
  const [onlyUnread, setOnlyUnread] = useState<boolean>(
    () => searchParams.get('unread_only') === 'true',
  )
  useEffect(() => {
    // The flagged views and the review queue drop the range for their own
    // sake; keep the one the user picked for the next visit.
    if (filterFlag || onlyUnread) return
    saveRange('transactions', filterFrom, filterTo)
  }, [filterFrom, filterTo, filterFlag, onlyUnread])
  const [filterMinAmount, setFilterMinAmount] = useState<string>(searchParams.get('min_amount') ?? '')
  const [filterMaxAmount, setFilterMaxAmount] = useState<string>(searchParams.get('max_amount') ?? '')
  const [tagFilters, setTagFilters] = useState<string[]>([])

  // When the page is opened with a `group_id`, fetch its name so the
  // active-filter chip is recognizable rather than a raw uuid.
  const { data: filterGroup } = useQuery({
    queryKey: ['groups', filterGroupId],
    queryFn: () => groupsApi.get(filterGroupId),
    enabled: !!filterGroupId && hasModule('split_groups'),
  })

  // Used to resolve the group name on shared transaction rows.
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

  const addTagFilter = (tag: string) => {
    const normalized = tag.startsWith('#') ? tag : `#${tag}`
    setTagFilters(prev => (prev.includes(normalized) ? prev : [...prev, normalized]))
    setPage(1)
  }
  const removeTagFilter = (tag: string) => {
    setTagFilters(prev => prev.filter(t => t !== tag))
    setPage(1)
  }
  const clearTagFilters = () => {
    setTagFilters([])
    setPage(1)
  }
  const [exporting, setExporting] = useState(false)
  const [transferDialogOpen, setTransferDialogOpen] = useState(false)
  const [receiptDialogOpen, setReceiptDialogOpen] = useState(false)
  const { enabled: documentAiEnabled } = useDocumentAiStatus()
  const [linkTransferDialogOpen, setLinkTransferDialogOpen] = useState(false)
  const [assetLinkTarget, setAssetLinkTarget] = useState<Transaction | null>(null)
  const [reimbursementTarget, setReimbursementTarget] = useState<
    { tx: Transaction; mode: ReimbursementDialogMode } | null
  >(null)
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [lastSelectedId, setLastSelectedId] = useState<string | null>(null)
  const grid = useTransactionsGridState()
  const [bulkCategory, setBulkCategory] = useState<string>('')
  const [bulkAddToGroupOpen, setBulkAddToGroupOpen] = useState(false)
  const [bulkAssetLinkOpen, setBulkAssetLinkOpen] = useState(false)
  const [bulkTagInput, setBulkTagInput] = useState<string>('')
  const [createRuleOpen, setCreateRuleOpen] = useState(false)
  const [createRuleInitialData, setCreateRuleInitialData] = useState<RuleDialogInitialData | undefined>(undefined)
  // The row a recurring bill is being created from (issue #429).
  const [recurringSource, setRecurringSource] = useState<Transaction | null>(null)
  // The list row to give focus back to when the form was opened from the
  // editor: the button that opened the form closes with the editor.
  const recurringReturnFocus = useRef<HTMLButtonElement | null>(null)
  useEffect(() => {
    if (recurringSource) return
    const target = recurringReturnFocus.current
    recurringReturnFocus.current = null
    if (target?.isConnected) target.focus({ preventScroll: true })
  }, [recurringSource])
  const [isBulkBarPulsing, setIsBulkBarPulsing] = useState(false)
  const [menuEpoch, setMenuEpoch] = useState(0)
  const bulkTagInputRef = useRef<HTMLInputElement>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout>>(null)
  const highlightId = searchParams.get('highlight')
  const highlightedRowRef = useRef<HTMLTableRowElement | null>(null)
  // Last URL query we synced from, to tell a genuine navigation apart from the
  // initial mount (and from StrictMode's double-invoke, which repeats the same
  // value). Starts null so the first run is recognized as the initial mount.
  const prevSearchRef = useRef<string | null>(null)

  // Sync state from URL when navigating (e.g. from the command palette) while
  // the page is already mounted. Typing in the search box does not touch the
  // URL, so this effect only fires on genuine navigation events.
  useEffect(() => {
    const search = searchParams.toString()
    // Skip re-runs with an unchanged query (e.g. StrictMode's second mount),
    // so they can't override the initial current-month default.
    if (prevSearchRef.current === search) return
    const isInitial = prevSearchRef.current === null
    prevSearchRef.current = search

    const nextQ = searchParams.get('q') ?? ''
    setViewMode(searchParams.get('view') === 'calendar' ? 'calendar' : 'list')
    setCalendarSelectedDate(searchParams.get('day') ?? '')
    setSearchInput(nextQ)
    setSearchQuery(nextQ)
    const tags = searchParams.get('tags');
    setTagFilters(tags ? tags.split(',') : []);
    setFilterPayee(searchParams.get('payee_id') ?? '')
    setFilterGroupId(searchParams.get('group_id') ?? '')
    setFilterType(searchParams.get('type') ?? '')
    setFilterStatus(searchParams.get('status') ?? '')
    setFilterUnpaid(searchParams.get('unpaid') === '1')
    setFilterFlag(parseFlagFilter(searchParams.get('flagged')))
    setFilterReimbursement(parseReimbursementFilter(searchParams.get('reimbursement')))
    const urlHideIgnored = searchParams.get('hide_ignored')
    if (urlHideIgnored !== null) setHideIgnored(urlHideIgnored === 'true')
    setOnlyUnread(searchParams.get('unread_only') === 'true')
    const categories = searchParams.get('category_id');
    setFilterCategoryIds(categories ? categories.split(',') : []);
    setFilterUncategorized(searchParams.get('uncategorized') === '1');
    const accounts = searchParams.get('account_id');
    setFilterAccountIds(accounts ? accounts.split(',') : []);
    const linkedCards = searchParams.get('linked_card_id');
    setFilterLinkedCardIds(linkedCards ? linkedCards.split(',') : []);
    const urlFrom = searchParams.get('from')
    const urlTo = searchParams.get('to')
    if (urlFrom || urlTo) {
      // Explicit range in the URL (shared/bookmarked link) wins.
      setFilterFrom(urlFrom ?? '')
      setFilterTo(urlTo ?? '')
    } else if (!isInitial) {
      // A genuine navigation cleared the range (e.g. Clear filters): show all.
      // On the initial mount we keep the current-month default seeded above.
      setFilterFrom('')
      setFilterTo('')
    }
    setFilterMinAmount(searchParams.get('min_amount') ?? '');
    setFilterMaxAmount(searchParams.get('max_amount') ?? '');
    setPage(1)
  }, [searchParams])

  // Keep the URL in sync with the current filters, so that the current page can be
  // refreshed, bookmarked or shared.
  useEffect(() => {
    const params = new URLSearchParams(
      [
        ['q', searchQuery],
        ['view', viewMode === 'calendar' ? 'calendar' : ''],
        ['day', viewMode === 'calendar' ? calendarSelectedDate : ''],
        ['tags', tagFilters.join(',')],
        ['payee_id', filterPayee],
        ['group_id', filterGroupId],
        ['type', filterType],
        ['status', filterStatus],
        ['unpaid', filterUnpaid ? '1' : ''],
        ['flagged', flagFilterToParam(filterFlag)],
        ['reimbursement', filterReimbursement],
        ['category_id', filterCategoryIds.join(',')],
        ['uncategorized', filterUncategorized ? '1' : ''],
        ['account_id', filterAccountIds.join(',')],
        ['linked_card_id', filterLinkedCardIds.join(',')],
        ['from', filterFrom],
        ['to', filterTo],
        ['min_amount', filterMinAmount],
        ['max_amount', filterMaxAmount],
        ['hide_ignored', hideIgnored ? 'true' : ''],
        ['unread_only', onlyUnread ? 'true' : ''],
      ].filter(([, v]) => v.length),
    );

    window.history.replaceState(
      null,
      '',
      params.size ? `?${params}` : window.location.pathname,
    );
  }, [
    searchQuery,
    viewMode,
    calendarSelectedDate,
    tagFilters,
    filterPayee,
    filterGroupId,
    filterType,
    filterStatus,
    filterUnpaid,
    filterFlag,
    filterReimbursement,
    filterCategoryIds,
    filterUncategorized,
    filterAccountIds,
    filterLinkedCardIds,
    filterFrom,
    filterTo,
    filterMinAmount,
    filterMaxAmount,
    hideIgnored,
    onlyUnread,
  ]);

  useEffect(() => {
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => {
      setSearchQuery(searchInput)
      setPage(1)
    }, 300)
    return () => { if (debounceRef.current) clearTimeout(debounceRef.current) }
  }, [searchInput])

  // Clear selection on page/filter change
  useEffect(() => {
    setSelectedIds(new Set())
    setLastSelectedId(null)
    setBulkCategory('')
  }, [page, filterAccountIds, filterLinkedCardIds, filterCategoryIds, filterUncategorized, filterPayee, filterType, filterStatus, filterFlag, filterReimbursement, filterFrom, filterTo, filterMinAmount, filterMaxAmount, searchQuery, onlyUnread])

  useEffect(() => {
    if (viewMode === 'calendar') {
      setFilterAccountIds((prev) => prev.length > 1 ? [] : prev)
      // The calendar ignores the card filter, so a card arriving from a link
      // must not linger here and narrow the export.
      setFilterLinkedCardIds((prev) => prev.length > 0 ? [] : prev)
      setSelectedIds(new Set())
      setLastSelectedId(null)
      setBulkCategory('')
    }
  }, [viewMode, filterAccountIds.length, filterLinkedCardIds.length])

  // Reset bulk category when selection changes so the same category can be re-applied
  useEffect(() => {
    setBulkCategory('')
  }, [selectedIds])

  // Scroll to and flash a highlighted row after navigation (e.g. opened via
  // the command palette). Re-runs whenever highlightId or the current data
  // set changes so that when results finish loading we animate the row.
  useEffect(() => {
    if (!highlightId) return
    const el = highlightedRowRef.current
    if (!el) return
    const raf = requestAnimationFrame(() => {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      el.classList.add('securo-highlight-flash')
    })
    const timer = setTimeout(() => {
      el.classList.remove('securo-highlight-flash')
    }, 2500)
    return () => {
      cancelAnimationFrame(raf)
      clearTimeout(timer)
      el.classList.remove('securo-highlight-flash')
    }
  }, [highlightId, searchQuery, filterPayee, filterCategoryIds, page])

  // Merge the global active-collection filter with the page's own account
  // filter (issue #105): an explicit on-page account selection wins; otherwise
  // scope to the active collection's accounts. null collection = all accounts.
  const effectiveAccountIds = filterAccountIds.length > 0
    ? filterAccountIds
    : (activeAccountIds ?? [])
  // Wallet-only collection active (zero accounts) and no explicit on-page
  // account filter → there are no matching transactions; show empty rather
  // than falling back to all accounts.
  const noAccounts = filterAccountIds.length === 0
    && activeAccountIds !== null && activeAccountIds.length === 0

  // The phone list draws a transfer as one card, so it asks for one row per
  // pair; the key keeps those answers apart from the other views' (#2688).
  const collapseTransfers = isMobile && viewMode === 'list'

  const { data, isLoading, isFetching, isSuccess, isFetchedAfterMount, fetchStatus, refetch } = useQuery({
    queryKey: ['transactions', page, limit, effectiveAccountIds, filterLinkedCardIds, filterCategoryIds, filterUncategorized, filterPayee, filterGroupId, filterType, filterStatus, filterUnpaid, filterFlag, filterReimbursement, filterFrom, filterTo, filterMinAmount, filterMaxAmount, hideIgnored, onlyUnread, searchQuery, tagFilters, isMobile ? 'date' : grid.sortBy, isMobile ? 'desc' : grid.sortDir, collapseTransfers],
    enabled: !noAccounts,
    queryFn: () =>
      transactions.list({
        page,
        limit,
        account_ids: effectiveAccountIds.length > 0 ? effectiveAccountIds : undefined,
        linked_card_ids: filterLinkedCardIds.length > 0 ? filterLinkedCardIds : undefined,
        category_ids: filterCategoryIds.length > 0 ? filterCategoryIds : undefined,
        payee_id: filterPayee || undefined,
        group_id: filterGroupId || undefined,
        type: filterType || undefined,
        status: filterStatus || undefined,
        unpaid_only: filterUnpaid || undefined,
        uncategorized: filterUncategorized ? true : undefined,
        from: filterFrom || undefined,
        to: filterTo || undefined,
        min_amount: filterMinAmount ? Number(filterMinAmount) : undefined,
        max_amount: filterMaxAmount ? Number(filterMaxAmount) : undefined,
        q: searchQuery || undefined,
        tags: tagFilters.length > 0 ? tagFilters : undefined,
        exclude_ignored: hideIgnored ? true : undefined,
        flagged: filterFlag === 'all' ? true : undefined,
        reimbursement: filterReimbursement || undefined,
        flag_due: filterFlag === 'overdue' || filterFlag === 'soon' ? filterFlag : undefined,
        unread_only: onlyUnread ? true : undefined,
        collapse_transfers: collapseTransfers || undefined,
        // Mobile has no column headers to change sort; force date-desc so
        // the date grouping always works correctly.
        ...(isMobile ? { sort_by: 'date', sort_dir: 'desc' as const } : grid.apiSort),
      }),
  })

  // `total` counts rows, which paging goes by; what is said in transactions
  // counts both legs of a collapsed transfer.
  const transactionTotal = data?.transaction_total ?? data?.total
  // Every transaction on the page, the incoming legs of collapsed rows too.
  const listedTransactions = useMemo(
    () => (data?.items ?? []).flatMap((tx) => (tx.transfer_leg ? [tx, tx.transfer_leg] : [tx])),
    [data?.items],
  )

  // "Mark all as read" clears every unread row of the workspace, whatever the
  // filters show, so the review queue also counts those (issue #411). The key
  // sits under ['transactions'], so every invalidation of the list refreshes it.
  const { data: workspaceUnread, refetch: refetchWorkspaceUnread } = useQuery({
    queryKey: ['transactions', 'unread-total', currentWorkspace?.id],
    enabled: onlyUnread && viewMode === 'list',
    queryFn: () => transactions.list({ page: 1, limit: 1, unread_only: true }),
    select: (result) => result.total,
  })

  // A fresh page can hold fewer pages than the one being shown: clearing the
  // last rows of the review queue is the usual way it happens. Clamp only
  // against a successful answer that arrived for the page on screen. A cached
  // total, even a fresh one, is asked again first; a refetch still running,
  // paused offline or failed leaves the page alone, so Refresh can retry it
  // (issue #636).
  useEffect(() => {
    if (!data || !isSuccess || fetchStatus !== 'idle') return
    const lastPage = Math.max(1, Math.ceil(data.total / limit))
    if (page <= lastPage) return
    if (!isFetchedAfterMount) {
      void refetch()
      return
    }
    setPage(lastPage)
  }, [data, isSuccess, isFetchedAfterMount, fetchStatus, limit, page, refetch])

  // A selected row can leave the visible page without the page or the filters
  // changing: opening an unread row in the review queue clears its marker and
  // the row drops out of the result. Reconcile the selection against the
  // latest successful response, so a bulk action never touches a row the
  // person can no longer see (issue #636).
  useEffect(() => {
    if (!data) return
    const visible = new Set(listedTransactions.map((tx) => tx.id))
    setSelectedIds((prev) => {
      if (prev.size === 0) return prev
      const next = new Set([...prev].filter((id) => visible.has(id)))
      // A pair is one card: with a single leg selected, neither stays.
      for (const tx of data.items) {
        const leg = tx.transfer_leg
        if (leg && next.has(tx.id) !== next.has(leg.id)) {
          next.delete(tx.id)
          next.delete(leg.id)
        }
      }
      return next.size === prev.size ? prev : next
    })
    setLastSelectedId((prev) => (prev && visible.has(prev) ? prev : null))
  }, [data, listedTransactions])

  const calendarMonth = steppedMonth
  const calendarAccountIds = filterAccountIds.length === 1 ? filterAccountIds : []
  const { data: calendarData, isLoading: calendarLoading, isFetching: calendarFetching, refetch: refetchCalendar } = useQuery({
    queryKey: ['transactions', 'calendar', calendarMonth, calendarAccountIds, calendarDateBasis],
    enabled: viewMode === 'calendar',
    queryFn: () => transactions.calendar({
      month: `${calendarMonth}-01`,
      account_ids: calendarAccountIds.length === 1 ? calendarAccountIds : undefined,
      date_basis: calendarDateBasis,
    }),
  })

  // Publish the active filters + result count to the global chat panel.
  // The agent uses this so "what about THIS list?" / "soma essas" /
  // "categorize these" resolve against the filtered view, not the user's
  // entire history. Free-form blob — backend turns it into a primer.
  const ctxFilters = {
    search: searchQuery || undefined,
    account_ids: effectiveAccountIds.length ? effectiveAccountIds : undefined,
    linked_card_ids: filterLinkedCardIds.length ? filterLinkedCardIds : undefined,
    category_ids: filterCategoryIds.length ? filterCategoryIds : undefined,
    payee_id: filterPayee || undefined,
    group_id: filterGroupId || undefined,
    type: filterType || undefined,
    status: filterStatus || undefined,
    unpaid_only: filterUnpaid || undefined,
    flagged: filterFlag || undefined,
    reimbursement: filterReimbursement || undefined,
    uncategorized: filterUncategorized || undefined,
    from: filterFrom || undefined,
    to: filterTo || undefined,
    min_amount: filterMinAmount || undefined,
    max_amount: filterMaxAmount || undefined,
    tags: tagFilters.length ? tagFilters : undefined,
    sort_by: grid.sortBy,
    sort_dir: grid.sortDir,
    page,
    limit,
  }
  const ctxKey = JSON.stringify(ctxFilters) + ':' + (transactionTotal ?? '')
  useRegisterPageChatContext(
    {
      path: '/transactions',
      label: 'Transactions',
      summary: transactionTotal != null
        ? `${transactionTotal} transaction(s) match the active filters (showing page ${page}, ${limit} per page).`
        : 'Transactions list with active filters.',
      filters: ctxFilters,
    },
    ctxKey,
  )

  const { data: categoriesList } = useQuery({
    queryKey: ['categories'],
    queryFn: categoriesApi.list,
  })

  // A category filter survives in the URL, so it can outlive the category
  // being hidden. Kept apart from the list that feeds the picker.
  const { data: allCategoriesList } = useQuery({
    queryKey: ['categories', 'management'],
    queryFn: categoriesApi.listIncludingHidden,
    enabled: filterCategoryIds.length > 0,
  })

  const { data: categoryGroupsList } = useQuery({
    queryKey: ['categoryGroups'],
    queryFn: categoryGroupsApi.list,
  })

  const { data: accountsList } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
  })
  const { data: linkedCardsList = [] } = useQuery({
    queryKey: ['accounts', 'linked-cards'],
    queryFn: () => accountsApi.linkedCards(),
  })

  const { data: payeesList } = useQuery({
    queryKey: ['payees'],
    queryFn: payeesApi.list,
    enabled: hasModule('payees'),
  })

  const { data: recurringList } = useQuery({
    queryKey: ['recurring'],
    queryFn: recurring.list,
    enabled: hasModule('recurring'),
  })
  const recurringById = useMemo(
    () => new Map((recurringList ?? []).map(item => [item.id, item])),
    [recurringList],
  )

  // Every open question, indexed by the money it is about. One request
  // for the page rather than one per row: the queue is small by design,
  // and if it ever is not, that is the rules wanting changing rather than
  // this needing pagination.
  //
  // Skipped entirely where neither set is on, so a workspace pays nothing
  // for a surface it cannot reach. Either one is enough: the recurring
  // matcher records its questions against a transaction exactly as the
  // invoice one does, and a personal workspace has only that one.
  const { data: openQuestions } = useQuery<ReconciliationSuggestion[]>({
    queryKey: ['reconciliation-suggestions'],
    queryFn: reconciliationApi.suggestions,
    enabled: hasModule('invoices') || hasModule('recurring'),
  })
  const suggestionsByTransaction = useMemo(
    () =>
      new Map(
        (openQuestions ?? [])
          .filter((s) => s.transaction?.id)
          .map((s) => [s.transaction!.id, s]),
      ),
    [openQuestions],
  )

  const { data: accountingModeData } = useQuery({
    queryKey: ['admin', 'accounting-mode'],
    queryFn: () => admin.accountingMode(),
    staleTime: 5 * 60 * 1000,
  })
  const isAccrual = accountingModeData?.mode === 'accrual'

  const invalidateAfterTxMutation = () => invalidateFinancialQueries(queryClient)

  const {
    mutation: createMutation,
    create: createTransaction,
    duplicateDraft,
    setDuplicateDraft,
    formResetKey,
    resetForm,
  } = useCreateTransaction({ onDone: () => setDialogOpen(false) })

  const updateMutation = useMutation({
    mutationFn: ({ id, ...data }: TransactionUpdatePayload & { id: string }) =>
      transactions.update(id, data),
    onSuccess: () => {
      invalidateAfterTxMutation()
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('transactions.updated'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (payload: { id: string; applyTo?: TransactionApplyScope }) =>
      transactions.delete(payload.id, payload.applyTo ?? 'this'),
    onSuccess: () => {
      invalidateAfterTxMutation()
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('transactions.deleted'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const postTodayMutation = useMutation({
    mutationFn: (id: string) => transactions.postToday(id),
    onSuccess: () => {
      invalidateAfterTxMutation()
      toast.success(t('transactions.updated'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  // The row's paid mark (issue #15): one click, no dialog, and no money moves.
  const togglePaidMutation = useMutation({
    mutationFn: (tx: Transaction) => transactions.update(tx.id, { is_paid: !tx.is_paid }),
    onSuccess: (updated) => {
      invalidateAfterTxMutation()
      toast.success(updated.is_paid
        ? t('transactions.paidSuccess')
        : t('transactions.unpaidSuccess'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  // Issue #636: opening a row is what clears its "new" marker. The badge is
  // a review hint, so a failure here must not stop the dialog from opening:
  // the row simply keeps the badge, and the toast says so.
  const markReadMutation = useMutation({
    mutationKey: MARK_READ_KEY,
    mutationFn: ({ id, workspaceId }: { id: string; workspaceId?: string }) =>
      transactions.markRead(id, workspaceId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['transactions'] }),
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })
  // Every read call still in flight, by row. `isPending` follows only the last
  // call: open, cancel and open again sends two, and the first can land after
  // the second (issue #2039).
  const pendingReadIds = useMutationState({
    filters: { mutationKey: MARK_READ_KEY, status: 'pending' },
    select: (mutation) => (mutation.state.variables as { id: string } | undefined)?.id,
  })

  // Issue #2039: the way back from opening a row. It closes the dialog, so
  // the row is seen with its "new" badge again in the list.
  const markUnreadMutation = useMutation({
    mutationFn: ({ id, workspaceId }: { id: string; workspaceId?: string }) =>
      transactions.markUnread(id, workspaceId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['transactions'] })
      toast.success(t('transactions.markUnreadDone'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const markAllReadMutation = useMutation({
    mutationFn: (workspaceId?: string) => transactions.markAllRead(workspaceId),
    onSuccess: () => {
      invalidateAfterTxMutation()
      toast.success(t('transactions.markAllReadDone'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const closeTransactionDialog = () => {
    setDialogOpen(false)
    setEditingTx(null)
    setDuplicateDraft(null)
    setPendingTransferCategoryUpdate(null)
    // Drop any prior mutation error so reopening the dialog
    // doesn't surface a stale message (issue #155).
    createMutation.reset()
    updateMutation.reset()
  }

  const openTransaction = (tx: Transaction, returnFocusTo?: HTMLButtonElement) => {
    // A viewer can open the row but cannot clear its marker, and a shared row
    // belongs to another workspace: skip a write that is bound to fail and
    // keep the dialog opening as before (issue #636).
    if (tx.is_read === false && canWrite && !tx.is_shared) {
      markReadMutation.mutate({ id: tx.id, workspaceId: currentWorkspace?.id })
    }
    editorReturnFocus.current = returnFocusTo ?? null
    setEditingTx(tx)
    setDialogOpen(true)
  }

  const openFromCard = (tx: Transaction, returnFocusTo?: HTMLButtonElement) => {
    if (tx.is_shared) {
      if (tx.group_id) navigate(`/groups/${tx.group_id}`)
      return
    }
    openTransaction(tx, returnFocusTo)
  }

  // The bar and the toasts count cards: a transfer is one, though the server
  // answers in transactions. Taken as the action starts, before the list moves.
  // `twice` is how many selected transfers have both sides in the server's
  // number; with only one side in it, the number is already right.
  const countCards = (counted?: (side: Transaction) => boolean) => ({
    cards: selectedCount,
    twice: counted
      ? filteredItems.filter(tx => tx.transfer_leg && selectedIds.has(tx.id)
        && counted(tx) && counted(tx.transfer_leg)).length
      : 0,
  })
  const inCards = (count: number, selection?: { cards: number }) =>
    Math.min(count, selection?.cards ?? count)
  const changedCards = (updated: number, selection?: { cards: number; twice: number }) =>
    inCards(Math.max(updated - (selection?.twice ?? 0), 0), selection)
  // The server's reading of a tag, in backend transaction_service: `#` added
  // when missing, and letters of any alphabet.
  const hasTag = (side: Transaction, tag: string) =>
    !!side.notes?.match(/#[\p{L}\p{N}_À-ž-]+/gu)?.includes(tag.startsWith('#') ? tag : `#${tag}`)

  const bulkCategorizeMutation = useMutation({
    // A transfer cannot be split across categories, so both sides are written.
    onMutate: () => countCards(() => true),
    mutationFn: ({ ids, categoryId }: { ids: string[]; categoryId: string | null }) =>
      transactions.bulkCategorize(ids, categoryId),
    onSuccess: (result, _variables, selection) => {
      // The backend never overwrites a split across categories; say how many
      // of the selected rows it left alone, or the count looks wrong.
      const skipped = result.skipped_split ?? 0
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      setBulkCategory('')
      toast.success(t('transactions.bulkSuccess', { count: changedCards(result.updated, selection) }), {
        description: skipped > 0 ? t('categoryLines.bulkSkipped', { count: inCards(skipped, selection) }) : undefined,
      })
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const bulkFlagMutation = useMutation({
    mutationFn: ({ ids, isFlagged }: { ids: string[]; isFlagged: boolean }) =>
      transactions.bulkFlag(ids, isFlagged),
    onMutate: () => countCards(),
    onSuccess: (result, { isFlagged }, selection) => {
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      toast.success(t(isFlagged ? 'transactions.bulkFlagSuccess' : 'transactions.bulkUnflagSuccess', { count: inCards(result.updated, selection) }))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const bulkAddTagsMutation = useMutation({
    mutationFn: ({ ids, tags }: { ids: string[]; tags: string[] }) =>
      transactions.bulkAddTags(ids, tags),
    onMutate: ({ tags }) => countCards(side => tags.some(tag => !hasTag(side, tag))),
    onSuccess: (result, _variables, selection) => {
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      setBulkTagInput('')
      toast.success(t('transactions.bulkSuccess', { count: changedCards(result.updated, selection) }))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const bulkRemoveTagsMutation = useMutation({
    mutationFn: ({ ids, tags }: { ids: string[]; tags: string[] }) =>
      transactions.bulkRemoveTags(ids, tags),
    onMutate: ({ tags }) => countCards(side => tags.some(tag => hasTag(side, tag))),
    onSuccess: (result, _variables, selection) => {
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      setBulkTagInput('')
      toast.success(t('transactions.bulkSuccess', { count: changedCards(result.updated, selection) }))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const bulkAddToGroupMutation = useMutation({
    mutationFn: ({ ids, payload }: { ids: string[]; payload: BulkAddToGroupSubmission }) =>
      transactions.bulkAddToGroup(ids, payload.groupId, {
        share_type: payload.share_type,
        member_splits: payload.member_splits,
      }),
    onMutate: () => countCards(),
    onSuccess: (result, _variables, selection) => {
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      setBulkAddToGroupOpen(false)
      const added = inCards(result.updated, selection)
      // What is left of the selection at most, so a card is never counted twice.
      const skipped = Math.min(result.skipped, (selection?.cards ?? Infinity) - added)
      if (skipped > 0) {
        toast.success(t('transactions.bulkAddToGroupPartial', { added, skipped }))
      } else {
        toast.success(t('transactions.bulkAddToGroupSuccess', { count: added }))
      }
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const linkTransferMutation = useMutation({
    mutationFn: (ids: [string, string]) => transactions.linkTransfer(ids),
    onSuccess: () => {
      invalidateAfterTxMutation()
      queryClient.invalidateQueries({ queryKey: ['transfer-candidates'] })
      setLinkTransferDialogOpen(false)
      setSelectedIds(new Set())
      toast.success(t('transactions.linkTransferSuccess'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const [bulkDeleteConfirmOpen, setBulkDeleteConfirmOpen] = useState(false)
  const bulkDeleteMutation = useMutation({
    mutationFn: ({ ids }: { ids: string[] }) => transactions.bulkDelete(ids),
    onMutate: () => countCards(),
    onSuccess: (result, _variables, selection) => {
      invalidateAfterTxMutation()
      setSelectedIds(new Set())
      setBulkDeleteConfirmOpen(false)
      toast.success(t('transactions.bulkDeleteSuccess', { count: inCards(result.deleted, selection) }))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const createCounterpartMutation = useMutation({
    mutationFn: ({ anchorId, toAccountId }: { anchorId: string; toAccountId: string }) =>
      transactions.createTransferCounterpart(anchorId, toAccountId),
    onSuccess: () => {
      invalidateAfterTxMutation()
      queryClient.invalidateQueries({ queryKey: ['transfer-candidates'] })
      setLinkTransferDialogOpen(false)
      setSelectedIds(new Set())
      toast.success(t('transactions.linkTransferSuccess'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const unlinkTransferMutation = useMutation({
    mutationFn: (pairId: string) => transactions.unlinkTransfer(pairId),
    onSuccess: () => {
      invalidateAfterTxMutation()
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('transactions.unlinkTransferSuccess'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const transferMutation = useMutation({
    mutationFn: (data: {
      from_account_id: string
      to_account_id: string
      amount: number
      date: string
      description: string
      notes?: string
      destination_amount?: number
    }) => transactions.createTransfer(data),
    onSuccess: () => {
      invalidateAfterTxMutation()
      setTransferDialogOpen(false)
      toast.success(t('transactions.transferCreated'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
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
        invalidateAfterTxMutation()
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
    const actions: { op: string; value: string }[] = tx.category_id
      ? [{ op: 'set_category', value: tx.category_id }]
      : [{ op: 'set_category', value: '' }]
    const tags = parseHashtags(tx.notes)
    if (tags.length > 0) {
      actions.push({ op: 'append_notes', value: tags.join(' ') })
    }
    setCreateRuleInitialData({ conditions, actions })
    setCreateRuleOpen(true)
  }

  const toggleSelect = (id: string, isShiftKey: boolean = false) => {
    setSelectedIds(prev => {
      const next = calculateRangeSelection(prev, lastSelectedId, id, filteredItems, isShiftKey, tx => !tx.is_shared)
      // The incoming leg of a collapsed transfer goes with its row.
      for (const tx of filteredItems) {
        if (!tx.transfer_leg) continue
        if (next.has(tx.id)) next.add(tx.transfer_leg.id)
        else next.delete(tx.transfer_leg.id)
      }
      return next
    })
    setLastSelectedId(id)
  }

  // Tag filtering is now applied server-side, so the visible list and the
  // page count both reflect the same filtered total — issue #88.
  const filteredItems = useMemo(() => data?.items ?? [], [data?.items])
  const selectableItems = filteredItems.filter(tx => !tx.is_shared)
  // What the screen counts: a selected transfer card is one, though the actions
  // take both of its ids.
  const selectedPairs = filteredItems.filter(tx => tx.transfer_leg && selectedIds.has(tx.transfer_leg.id)).length
  const selectedCount = selectedIds.size - selectedPairs

  // Group transactions by date for the mobile card view
  const groupedByDate = useMemo(() => {
    const groups: { date: string; items: Transaction[] }[] = []
    let current: { date: string; items: Transaction[] } | null = null
    for (const tx of filteredItems) {
      const reportingDate = listDate(tx)
      if (!current || current.date !== reportingDate) {
        current = { date: reportingDate, items: [] }
        groups.push(current)
      }
      current.items.push(tx)
    }
    return groups
  }, [filteredItems])

  const dayBlocks = isMobile && !isLoading && filteredItems.length > 0

  // Pre-resolve accounts into a Map for O(1) lookup in the mobile card view
  const accountById = useMemo(() => {
    const map = new Map<string, typeof accountsList extends (infer T)[] | undefined ? T : never>()
    for (const a of accountsList ?? []) map.set(a.id, a)
    return map
  }, [accountsList])
  // A new transaction never starts on a guessed account (#1114), but with the
  // list filtered to one open account that account is the one meant (#460).
  const filteredAccount = filterAccountIds.length === 1 ? accountById.get(filterAccountIds[0]) : undefined
  const newTransactionAccountId = filteredAccount && !filteredAccount.is_closed ? filteredAccount.id : undefined

  const toggleSelectAll = () => {
    if (!selectableItems.length) return
    const allSelected = selectableItems.every(tx => selectedIds.has(tx.id))
    if (allSelected) {
      setSelectedIds(new Set())
    } else {
      setSelectedIds(new Set(selectableItems.map(tx => tx.id)))
    }
  }

  const allSelected = selectableItems.length > 0 && selectableItems.every(tx => selectedIds.has(tx.id))
  const someSelected = selectableItems.some(tx => selectedIds.has(tx.id)) && !allSelected

  // Net total of the currently-selected rows (issue #185). Selection is
  // always page-scoped (cleared on page/filter change), so summing the
  // visible page covers every selected id. Cross-currency rows use their
  // primary-currency amount; credits add, debits subtract.
  const selectedNet = useMemo(() => {
    let net = 0
    for (const tx of listedTransactions) {
      if (!selectedIds.has(tx.id)) continue
      const base = Math.abs(Number(tx.amount_primary ?? tx.amount))
      net += tx.type === 'credit' ? base : -base
    }
    return net
  }, [listedTransactions, selectedIds])

  // Resolve the currently-selected transactions into a valid debit/credit pair
  // for the "Link as transfer" action. Returns null if the pair is invalid
  // (wrong count, same account, same type, or already linked).
  const linkablePair = useMemo(() => {
    if (selectedIds.size !== 2) return null
    const selected = (data?.items ?? []).filter(tx => selectedIds.has(tx.id))
    if (selected.length !== 2) return null
    if (selected.some(tx => tx.transfer_pair_id)) return null
    if (selected[0].account_id === selected[1].account_id) return null
    const debit = selected.find(tx => tx.type === 'debit')
    const credit = selected.find(tx => tx.type === 'credit')
    if (!debit || !credit) return null
    return { debit, credit }
  }, [selectedIds, data?.items])

  // Single-selection picker mode: when exactly one unlinked transaction is
  // selected, the user can search for its counterpart across all accounts.
  const linkAnchor = useMemo(() => {
    if (selectedIds.size !== 1) return null
    const selected = (data?.items ?? []).find(tx => selectedIds.has(tx.id))
    if (!selected) return null
    if (selected.transfer_pair_id) return null
    return selected
  }, [selectedIds, data?.items])

  const canOpenLinkDialog = !!linkablePair || !!linkAnchor
  const linkDisabledTooltip =
    !canOpenLinkDialog && selectedCount >= 2
      ? t('transactions.linkTransferInvalidPair')
      : undefined

  const totalPages = data ? Math.ceil(data.total / limit) : 0

  const handleFocusTagInput = () => {
    setIsBulkBarPulsing(true)
    setTimeout(() => {
      bulkTagInputRef.current?.focus()
    }, 50)
    setTimeout(() => {
      setIsBulkBarPulsing(false)
    }, 800)
  }

  const isTransferCategoryPromptOpen = !!pendingTransferCategoryUpdate

  const submitPendingTransferCategoryUpdate = (applyToTransferPair: boolean) => {
    if (!pendingTransferCategoryUpdate) return
    const { id, data } = pendingTransferCategoryUpdate
    updateMutation.mutate({
      id,
      ...data,
      apply_to_transfer_pair: applyToTransferPair,
    })
    setPendingTransferCategoryUpdate(null)
  }

  const handleTransactionSave = (
    data: TransactionSavePayload,
    recurringData?: { frequency: string; end_date?: string },
    installmentData?: InstallmentSeriesInput,
    pendingFiles?: File[],
    action?: SaveAction,
  ) => {
    if (!editingTx) {
      createTransaction(data, recurringData, installmentData, pendingFiles, action)
      return
    }

    const isTransferCategoryChange =
      !!editingTx.transfer_pair_id &&
      Object.prototype.hasOwnProperty.call(data, 'category_id') &&
      data.category_id !== editingTx.category_id

    if (isTransferCategoryChange) {
      setPendingTransferCategoryUpdate({ id: editingTx.id, data })
      return
    }

    updateMutation.mutate({ id: editingTx.id, ...data })
  }

  // Open the Add Transaction dialog seeded from an existing row's
  // fields (issue #158). Identity-bearing fields (id, transfer_pair,
  // installment series, splits) are dropped so the dialog treats the
  // result as a brand-new transaction; the user can tweak the date or
  // any other field before saving.
  const handleDuplicateTransaction = (tx: Transaction) => {
    const draft: TransactionEditPayload = {
      description: tx.description,
      amount: tx.amount,
      currency: tx.currency,
      type: tx.type,
      date: tx.date,
      account_id: tx.account_id,
      category_id: tx.category_id,
      payee_id: tx.payee_id,
      payee: tx.payee,
      payee_name: tx.payee_name,
      notes: tx.notes,
    }
    setEditingTx(null)
    resetForm(draft)
    setDialogOpen(true)
  }

  // Read one transaction and open it. `isCurrent` drops the answer, and its
  // error, once whoever asked has moved on.
  const fetchAndOpen = async (
    id: string,
    { returnFocusTo, isCurrent = () => true }: { returnFocusTo?: HTMLButtonElement; isCurrent?: () => boolean } = {},
  ) => {
    try {
      const tx = await transactions.get(id)
      if (!isCurrent()) return
      setDuplicateDraft(null)
      openTransaction(tx, returnFocusTo)
    } catch {
      if (!isCurrent()) return
      if (returnFocusTo?.isConnected) returnFocusTo.focus({ preventScroll: true })
      toast.error(t('common.error'))
    }
  }

  // A link that names one transaction (`?open=<id>`, from a plugin's
  // notification, ADR 0098) opens it wherever its row is: the range and the
  // page in view may not hold it. Once per navigation: following the link
  // again opens it again, and nothing else on the page does. While it loads,
  // whatever the person does next wins: another navigation, leaving the page,
  // opening or closing a dialog, or switching workspace drops the link for
  // good, so its late answer (or error) never shows.
  const location = useLocation()
  const openId = searchParams.get('open')
  const pendingLink = useRef<symbol | null>(null)
  const openLinked = useEffectEvent((id: string, link: symbol) =>
    fetchAndOpen(id, { isCurrent: () => pendingLink.current === link }),
  )
  // Before the effect that starts a link: on the first render both run, and
  // this one must not drop the link the other has just started.
  useEffect(() => {
    pendingLink.current = null
  }, [dialogOpen, editingTx, currentWorkspace?.id])
  useEffect(() => {
    if (!openId) return
    const link = Symbol(openId)
    pendingLink.current = link
    void openLinked(openId, link)
    return () => {
      if (pendingLink.current === link) pendingLink.current = null
    }
  }, [openId, location.key])

  const handleOpenCalendarTransaction = (id: string, returnFocusTo?: HTMLButtonElement) => {
    pendingLink.current = null
    return fetchAndOpen(id, { returnFocusTo })
  }

  // Flags are something to come back to and the review queue holds whatever
  // arrived unread, both often from earlier months: either one opens on the
  // whole history, and the range comes back when neither is on.
  const switchAllDatesView = (wasOn: boolean, isOn: boolean) => {
    if (isOn && !wasOn) {
      rangeBeforeAllDatesRef.current = { from: filterFrom, to: filterTo }
      setFilterFrom('')
      setFilterTo('')
    } else if (!isOn && wasOn) {
      const previous = rangeBeforeAllDatesRef.current
      // Only when the user has not picked another range in the meantime.
      if (previous && !filterFrom && !filterTo) {
        setFilterFrom(previous.from)
        setFilterTo(previous.to)
      }
      rangeBeforeAllDatesRef.current = null
    }
  }

  const handleFlagFilterChange = (next: FlagFilter) => {
    switchAllDatesView(Boolean(filterFlag) || onlyUnread, Boolean(next) || onlyUnread)
    setFilterFlag(next)
    setPage(1)
  }

  const handleHideIgnoredChange = (next: boolean) => {
    setHideIgnored(next)
    setPage(1)
    try {
      localStorage.setItem(HIDE_IGNORED_STORAGE_KEY, String(next))
    } catch {
      // Private mode or a full quota: the filter still applies for this visit.
    }
  }

  const handleOnlyUnreadChange = (next: boolean) => {
    switchAllDatesView(Boolean(filterFlag) || onlyUnread, Boolean(filterFlag) || next)
    setOnlyUnread(next)
    setPage(1)
  }

  const handleExport = async () => {
    setExporting(true)
    try {
      if (selectedIds.size > 0) {
        // Selection-only export bypasses other filters and hits the
        // backend's `transaction_ids` short-circuit.
        await transactions.export({ transaction_ids: Array.from(selectedIds) })
      } else {
        await transactions.export({
          account_ids: effectiveAccountIds.length > 0 ? effectiveAccountIds : undefined,
          linked_card_ids: filterLinkedCardIds.length > 0 ? filterLinkedCardIds : undefined,
          category_ids: filterCategoryIds.length > 0 ? filterCategoryIds : undefined,
          payee_id: filterPayee || undefined,
          type: filterType || undefined,
          status: filterStatus || undefined,
          uncategorized: filterUncategorized ? true : undefined,
          from: filterFrom || undefined,
          to: filterTo || undefined,
          q: searchQuery || undefined,
          tags: tagFilters.length > 0 ? tagFilters : undefined,
          exclude_ignored: hideIgnored ? true : undefined,
          flagged: filterFlag === 'all' ? true : undefined,
          reimbursement: filterReimbursement || undefined,
          flag_due: filterFlag === 'overdue' || filterFlag === 'soon' ? filterFlag : undefined,
          unpaid_only: filterUnpaid ? true : undefined,
          unread_only: onlyUnread ? true : undefined,
        })
      }
      toast.success(t('transactions.exportSuccess'))
    } catch {
      toast.error(t('transactions.exportError'))
    } finally {
      setExporting(false)
    }
  }

  // Resize: track which column is being dragged so we can clear listeners
  // when the gesture ends. The width is committed to grid state on every
  // pointermove for live feedback (cheap — single React state update).
  const resizingRef = useRef<{ id: ColumnId; startX: number; startWidth: number } | null>(null)
  const startResize = (e: React.PointerEvent<HTMLSpanElement>, col: ColumnDef) => {
    e.preventDefault()
    e.stopPropagation()
    resizingRef.current = { id: col.id, startX: e.clientX, startWidth: grid.widthOf(col.id) }
    // The handle is on the column's end edge: the left one in right-to-left layouts.
    const towardEnd = getComputedStyle(e.currentTarget).direction === 'rtl' ? -1 : 1
    const onMove = (ev: PointerEvent) => {
      const r = resizingRef.current
      if (!r) return
      grid.setWidth(r.id, r.startWidth + towardEnd * (ev.clientX - r.startX))
    }
    const onUp = () => {
      resizingRef.current = null
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }

  const renderHeaderCell = (col: ColumnDef) => {
    const isSorted = grid.sortBy === col.id
    const sortIndicator = isSorted ? (grid.sortDir === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />) : null
    const alignClass = col.align === 'right' ? 'text-end' : 'text-start'
    const justify = col.align === 'right' ? 'justify-end' : 'justify-start'
    const cursorClass = col.sortable ? 'cursor-pointer select-none hover:text-foreground' : ''
    // Match the amount/attachments body cells' pe-5 so right-aligned
    // headers line up with their values (issue #161 polish).
    const padX = col.align === 'right' ? 'pe-5' : ''
    return (
      <TableHead
        key={col.id}
        style={{ width: grid.widthOf(col.id), minWidth: grid.widthOf(col.id) }}
        className={`relative text-xs font-medium text-muted-foreground py-3 ${alignClass} ${padX}`}
        onClick={() => { if (col.sortable) grid.toggleSort(col.id) }}
      >
        <div className={`flex items-center gap-1 ${justify} ${cursorClass}`}>
          <span className="truncate">{t(col.labelKey)}</span>
          {sortIndicator}
        </div>
        <span
          onPointerDown={(e) => startResize(e, col)}
          onClick={(e) => e.stopPropagation()}
          aria-hidden="true"
          className="absolute end-0 top-0 h-full w-2 -me-1 cursor-col-resize select-none hover:bg-primary/40 active:bg-primary/60"
        />
      </TableHead>
    )
  }

  const stripHashtags = (notes: string) => notes.replace(/#[\wÀ-ž-]+/g, '').trim()

  const renderAmountCell = (tx: Transaction) => {
    const displayAmount = tx.is_shared && tx.viewer_share != null
      ? Number(tx.viewer_share)
      : Number(tx.amount)
    return (
      <>
        <span
          className={`text-xs md:text-sm font-bold tabular-nums ${
            tx.is_ignored ? 'text-gray-500': tx.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'
          }`}
        >
          {mask(
            ltrAmount(`${tx.is_ignored ? ' ' : tx.type === 'credit' ? '+' : '−'}${formatCurrency(
              Math.abs(displayAmount),
              tx.currency,
              locale,
            )}`),
          )}
        </span>
        {tx.is_shared && (
          <p className="text-[10px] text-muted-foreground tabular-nums">
            {t('splitGroups.sharedRowParent', {
              total: formatCurrency(Math.abs(Number(tx.amount)), tx.currency, locale),
            })}
          </p>
        )}
        {!tx.is_shared && tx.viewer_share != null
          && Math.abs(Number(tx.viewer_share)) !== Math.abs(Number(tx.amount)) && (
          <p className="text-[10px] text-muted-foreground tabular-nums">
            {t('splitGroups.ownerRowYourShare', {
              share: formatCurrency(Math.abs(Number(tx.viewer_share)), tx.currency, locale),
            })}
          </p>
        )}
        <ReimbursementAmountNote tx={tx} locale={locale} mask={mask} />
        {tx.amount_primary != null && tx.currency !== userCurrency && (
          <div className="flex items-center justify-end gap-1">
            {tx.fx_fallback && (
              <span title={t('transactions.fxFallbackTooltip')}><AlertTriangle size={11} className="text-amber-500 shrink-0" /></span>
            )}
            <span className="text-[10px] text-muted-foreground tabular-nums">
              {mask(formatCurrency(Math.abs(tx.amount_primary), userCurrency, locale))}
            </span>
          </div>
        )}
      </>
    )
  }

  const renderDescriptionCell = (tx: Transaction) => {
    const showInlineDate = !grid.isVisible('date')
    const showInlineNotes = !grid.isVisible('notes')
    const showInlineTags = !grid.isVisible('tags')
    const noteText = tx.notes ? stripHashtags(tx.notes) : ''
    const noteTags = tx.notes ? parseHashtags(tx.notes) : []
    // A long group or author name truncates inside its badge, so the label
    // doubles as its own tooltip and stays readable on hover.
    const groupBadgeLabel = tx.group_id
      ? tx.is_shared && tx.parent_owner_name
        ? t('splitGroups.sharedRowBadgeAuthor', {
            author: tx.parent_owner_name,
            group: groupNameById.get(tx.group_id) ?? '',
          })
        : t('splitGroups.ownerRowBadge', {
            group: groupNameById.get(tx.group_id) ?? '',
          })
      : ''
    return (
      <div className="flex items-center gap-2 md:gap-3">
        <TransactionCategoryIcon tx={tx} size="lg" />
        <div className="min-w-0 flex-1">
          {/* The column has a fixed width, so a row carrying several badges
              (transfer with its counterpart account, report exclusion, an
              installment counter) runs past the cell and paints over the
              Category column next to it (issue #1306). Wrapping keeps every
              badge inside the cell: they move to a second line instead of
              escaping, and the description keeps its own width rather than
              being squeezed to nothing. The overflow guard is the backstop:
              the column can be dragged down to 41px, narrower than a single
              badge, and there the badges clip at the cell edge instead. */}
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 overflow-hidden">
            {/* A long description truncates; the hint shows it in full, also
                to a viewer who cannot open the row. */}
            <Hint label={tx.description}>
              <p
                tabIndex={0}
                className="max-w-full text-sm font-semibold text-foreground truncate rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {tx.description}
              </p>
            </Hint>
            {tx.group_id && (
              <span
                className="inline-flex max-w-full items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-violet-700 bg-violet-50 border border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900 px-1.5 py-0.5 rounded-full"
                title={t('splitGroups.sharedRowTooltip')}
              >
                <span className="truncate" title={groupBadgeLabel}>{groupBadgeLabel}</span>
              </span>
            )}
            <PaybackBadge tx={tx} />
            {/* The invoice this settles. Same badge shape as the split
                and transfer markers beside it, and absent entirely in a
                workspace without the invoicing module — the server does
                not send the field there. */}
            {/* One badge per invoice this row settles: a payout net of
                fees settles several, and showing only the last one read
                as if the others had never been paid. */}
            {/* A question waiting on this row. The confirmed link above
                is green and settled; this is amber and open, because it
                is not a fact yet. It lived only in a tab on the rules
                page, which meant you found out a question existed by
                going somewhere you had no reason to go. */}
            {suggestionsByTransaction.get(tx.id) && (
              <Link
                to="/rules?tab=queue"
                onClick={(e) => e.stopPropagation()}
                title={t('transactions.suggestionBadgeTooltip')}
                className="inline-flex max-w-full items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-amber-700 bg-amber-50 border border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-900 px-1.5 py-0.5 rounded-full hover:bg-amber-100 dark:hover:bg-amber-950/70 transition-colors"
              >
                <HelpCircle className="h-3 w-3 shrink-0" />
                <span className="truncate">{t('transactions.suggestionBadge')}</span>
              </Link>
            )}
            {(tx.invoice_links ?? []).map((link) => (
              <Link
                key={link.invoice_id}
                to={`/invoices/${link.invoice_id}`}
                onClick={(e) => e.stopPropagation()}
                title={t('transactions.invoiceBadgeTooltip')}
                className="inline-flex max-w-full items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-emerald-700 bg-emerald-50 border border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900 px-1.5 py-0.5 rounded-full hover:bg-emerald-100 dark:hover:bg-emerald-950/70 transition-colors"
              >
                <Receipt className="h-3 w-3 shrink-0" />
                <span className="truncate">
                  {link.external_number
                    ? t('transactions.invoiceBadge', { number: link.external_number })
                    : link.number != null
                      ? t('transactions.invoiceBadge', { number: link.number })
                      : t('transactions.invoiceBadgeNoNumber')}
                </span>
              </Link>
            ))}
            {/* The label and the two icons keep their size, so that a
                narrow column shortens the counterpart account name and
                not the word that says what the badge is. Past the point
                where even that no longer fits, the badge clips at the
                cell edge rather than carrying on into the next column. */}
            {/* Issue #636: a row nobody has opened yet. The dot keeps the
                badge readable even where the cell is too narrow for the
                word. */}
            {tx.is_read === false && !tx.is_shared && (
              <span
                title={t('transactions.newBadgeTooltip')}
                className="inline-flex shrink-0 items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-sky-700 bg-sky-50 border border-sky-200 px-1.5 py-0.5 rounded-full dark:text-sky-300 dark:bg-sky-500/15 dark:border-sky-500/30"
              >
                <span className="h-1.5 w-1.5 rounded-full bg-sky-500" aria-hidden="true" />
                {t('transactions.newBadge')}
              </span>
            )}
            {isTransferTransaction(tx) && (
              <span className="inline-flex max-w-full items-center gap-1 overflow-hidden text-[10px] font-semibold uppercase tracking-wide text-blue-600 bg-blue-50 border border-blue-200 px-1.5 py-0.5 rounded-full">
                <ArrowLeftRight className="h-3 w-3 shrink-0" />
                <span className="shrink-0">{t('transactions.transfer')}</span>
                {tx.transfer_counterpart && (
                  <Link
                    to={`/accounts/${tx.transfer_counterpart.account_id}`}
                    onClick={(e) => e.stopPropagation()}
                    title={tx.transfer_counterpart.account_name}
                    className="normal-case tracking-normal font-medium max-w-[180px] truncate hover:underline"
                  >
                    {tx.transfer_counterpart.account_name}
                  </Link>
                )}
                <span className="shrink-0" title={t('transactions.transferTooltip')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
              </span>
            )}
            {tx.is_ignored &&
              (
              <span className="inline-flex max-w-full items-center gap-1 text-xs text-gray-600 font-normal bg-gray-100 border border-gray-200 rounded px-1.5 py-0.5">
                <EyeClosed className="h-3 w-3 shrink-0" />
                <span className="truncate">{t('transactions.ignored')}</span>
                <span className="shrink-0" title={t('transactions.ignoreTransferHint')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
              </span>
                            )
            }
            {/* Distinct from Ignored on purpose: this row still moves the
                balance, so its amount keeps its colour and sign and only
                the badge marks it. Ignored greys the amount out instead. */}
            {tx.exclude_from_pnl && !tx.is_ignored && (
              <span className="inline-flex max-w-full items-center gap-1 text-xs text-slate-600 font-normal bg-slate-100 border border-slate-200 rounded px-1.5 py-0.5 dark:text-slate-300 dark:bg-slate-500/15 dark:border-slate-500/30">
                <ChartNoAxesColumn className="h-3 w-3 shrink-0" />
                <span className="truncate">{t('transactions.excludedFromReports')}</span>
                <span className="shrink-0" title={t('transactions.excludeFromReportsHint')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
              </span>
            )}
            <TransactionFlagMarker tx={tx} locale={dateLocale} />
            {/* The paid mark (issue #15): a badge while the money has not
                moved, and the badge itself is the way to settle it. A paid
                row gets nothing here, so the list stays quiet. */}
            {tx.is_paid === false && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation()
                  togglePaidMutation.mutate(tx)
                }}
                disabled={!canWrite || tx.is_shared || togglePaidMutation.isPending}
                title={t('transactions.markPaidHint')}
                aria-label={t('transactions.markPaid')}
                className="inline-flex shrink-0 items-center gap-1 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-700 hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-60 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-400 dark:hover:bg-amber-500/20"
              >
                <CircleDashed size={11} className="shrink-0" />
                <span className="truncate">{t('transactions.unpaid')}</span>
              </button>
            )}
            {tx.recurring_transaction_id != null && (
              <span
                className="inline-flex max-w-full items-center text-[10px] font-semibold uppercase tracking-wide text-primary bg-primary/5 border border-primary/10 px-1.5 py-0.5 rounded-full"
                title={t('transactions.recurringLinkedTooltip')}
              >
                <span className="truncate">{t('transactions.recurringBadge')}</span>
              </span>
            )}
            {/* The API sends the links only with the assets module on; the
                dialog behind the click goes through the module's routes. A
                viewer opens it to read the links. */}
            {tx.asset_links && tx.asset_links.length > 0 && (
              <AssetLinkChip
                links={tx.asset_links}
                onClick={assetsOn && !tx.is_shared ? () => setAssetLinkTarget(tx) : undefined}
              />
            )}
            {tx.installment_number != null && tx.total_installments != null && (
              <span
                className="inline-flex shrink-0 items-center text-[10px] font-bold tabular-nums text-amber-700 dark:text-amber-400 bg-amber-100 dark:bg-amber-500/20 border border-amber-200 dark:border-amber-500/30 px-1.5 py-0.5 rounded-full"
                title={tx.installment_total_amount != null
                  ? t('transactions.installmentTooltip', { count: tx.total_installments, total: tx.installment_total_amount })
                  : undefined}
              >
                {tx.installment_number}/{tx.total_installments}
              </span>
            )}
            {shouldShowPendingBadge(tx) && (
              <span
                title={t('transactions.pending')}
                className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10"
              >
                <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
              </span>
            )}
            <PostTodayButton
              id={tx.id}
              status={tx.status}
              source={tx.source}
              canWrite={canWrite}
              onPostToday={(id) => postTodayMutation.mutate(id)}
            />
            {(tx.attachment_count ?? 0) > 0 && (
              <Paperclip size={12} className="text-muted-foreground shrink-0" />
            )}
          </div>
          <ReportingDateBadge tx={tx} locale={dateLocale} />
          {showInlineDate && (
            <p className="text-xs text-muted-foreground mt-0.5">{new Date(listDate(tx) + 'T00:00:00').toLocaleDateString(dateLocale)}</p>
          )}
          {(showInlineNotes || showInlineTags) && tx.notes && (
            <div className="mt-1 space-y-0.5">
              {showInlineNotes && noteText && (
                <p className="text-xs text-muted-foreground italic leading-snug truncate">{noteText}</p>
              )}
              {showInlineTags && noteTags.length > 0 && (
                <div className="flex flex-wrap gap-1">
                  {noteTags.map((tag) => (
                    <span
                      key={tag}
                      className="inline-block text-[11px] font-medium bg-primary/5 text-primary border border-primary/10 px-1.5 py-0 rounded-full leading-5 cursor-pointer hover:bg-primary/10 transition-colors"
                      onClick={(e) => { e.stopPropagation(); addTagFilter(tag) }}
                    >
                      {tag}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    )
  }

  const renderBodyCell = (col: ColumnDef, tx: Transaction) => {
    const widthStyle = { width: grid.widthOf(col.id), minWidth: grid.widthOf(col.id) }
    const alignClass = col.align === 'right' ? 'text-end' : ''
    const baseClass = `py-2.5 ${alignClass}`
    switch (col.id) {
      case 'date':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-sm text-muted-foreground tabular-nums`}>
            {new Date(listDate(tx) + 'T00:00:00').toLocaleDateString(dateLocale)}
          </TableCell>
        )
      case 'description':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} ps-2 max-w-0`}>
            {renderDescriptionCell(tx)}
          </TableCell>
        )
      case 'category':
        return (
          <TableCell key={col.id} style={widthStyle} className={baseClass}>
            {isFullyAllocatedReimbursement(tx) ? <ReimbursementBadge /> : <TransactionCategoryLabel tx={tx} />}
          </TableCell>
        )
      case 'account': {
        const acc = accountsList?.find((a) => a.id === tx.account_id)
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-sm text-muted-foreground`}>
            {acc ? (
              <span className="flex items-center gap-2 min-w-0">
                <AccountIcon account={acc} size="sm" />
                <span className="truncate">{getAccountName(acc)}</span>
              </span>
            ) : (
              <span className="text-muted-foreground">—</span>
            )}
          </TableCell>
        )
      }
      case 'amount':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} pe-5`}>
            {renderAmountCell(tx)}
          </TableCell>
        )
      case 'payee': {
        // A long name truncates so it cannot run over the amount; the hint
        // shows it in full, also to a viewer who cannot open the row.
        const payee = tx.payee_name ?? tx.payee
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-sm text-muted-foreground max-w-0`}>
            {payee ? (
              <Hint label={payee}>
                <span
                  tabIndex={0}
                  data-testid="transaction-payee"
                  className="block truncate rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {payee}
                </span>
              </Hint>
            ) : (
              <span className="text-muted-foreground">—</span>
            )}
          </TableCell>
        )
      }
      case 'notes': {
        const text = tx.notes ? stripHashtags(tx.notes) : ''
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-xs text-muted-foreground italic max-w-0 truncate`}>
            {text || <span className="not-italic">—</span>}
          </TableCell>
        )
      }
      case 'tags': {
        const tags = tx.notes ? parseHashtags(tx.notes) : []
        return (
          <TableCell key={col.id} style={widthStyle} className={baseClass}>
            {tags.length === 0 ? (
              <span className="text-muted-foreground">—</span>
            ) : (
              <div className="flex flex-wrap gap-1">
                {tags.map((tag) => (
                  <span
                    key={tag}
                    className="inline-block text-[11px] font-medium bg-primary/5 text-primary border border-primary/10 px-1.5 py-0 rounded-full leading-5 cursor-pointer hover:bg-primary/10"
                    onClick={(e) => { e.stopPropagation(); addTagFilter(tag) }}
                  >
                    {tag}
                  </span>
                ))}
              </div>
            )}
          </TableCell>
        )
      }
      case 'attachments':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} pe-5 text-sm text-muted-foreground tabular-nums`}>
            {(tx.attachment_count ?? 0) > 0 ? (
              <span className="inline-flex items-center gap-1 justify-end w-full">
                <Paperclip size={12} />{tx.attachment_count}
              </span>
            ) : <span>—</span>}
          </TableCell>
        )
      case 'type':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-sm`}>
            <span className={tx.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'}>
              {tx.type === 'credit' ? t('transactions.typeIncome') : t('transactions.typeExpense')}
            </span>
          </TableCell>
        )
      case 'status':
        return (
          <TableCell key={col.id} style={widthStyle} className={`${baseClass} text-sm text-muted-foreground capitalize`}>
            {tx.status === 'pending'
              ? t('transactions.statusPending')
              : t('transactions.statusPosted')}
          </TableCell>
        )
    }
  }

  // A single non-shared, non-transfer row selected can be duplicated; shared
  // and transfer rows can't (issue #158). Computed once for both the desktop
  // button and the mobile overflow menu.
  const selectedSingleTx = canWrite && selectedIds.size === 1
    ? filteredItems.find(tx => selectedIds.has(tx.id))
    : undefined
  const duplicableTx = selectedSingleTx && !selectedSingleTx.is_shared && !selectedSingleTx.transfer_pair_id
    ? selectedSingleTx
    : null
  // A reimbursement link needs one own row that reports count; the server
  // refuses the rest with a reason.
  const reimbursableTx = selectedSingleTx && !selectedSingleTx.is_shared && !selectedSingleTx.transfer_pair_id
    && !selectedSingleTx.is_ignored && !selectedSingleTx.exclude_from_pnl
    ? selectedSingleTx
    : null
  // A payout comes in as a credit; the server refuses a transfer leg too.
  // Offered where the server would accept the link, and where links already
  // exist so they can be edited or removed.
  const assetLinkableTx = assetsOn && selectedSingleTx
    && (canLinkAsPayout(selectedSingleTx) || (selectedSingleTx.asset_links?.length ?? 0) > 0)
    ? selectedSingleTx
    : null
  // The flag action unflags when every selected row is already flagged,
  // and flags the whole selection otherwise.
  const selectedRows = filteredItems.filter(tx => selectedIds.has(tx.id))
  // One row opens its own dialog, where a credit can be split or its links
  // edited; several link whole, skipping what cannot be linked.
  const canOpenAssetLink = !!assetLinkableTx
    || (assetsOn && canWrite && selectedRows.length > 1 && selectedRows.some(isUnlinkedPayout))
  const openAssetLink = () => {
    if (assetLinkableTx) setAssetLinkTarget(assetLinkableTx)
    else setBulkAssetLinkOpen(true)
  }
  const assetLinkLabel = assetLinkableTx?.asset_links?.length ? t('assetIncome.editLink') : t('assetIncome.linkAction')
  const selectedTransactions = listedTransactions.filter(tx => selectedIds.has(tx.id))
  const selectionAllFlagged = selectedTransactions.length > 0 && selectedTransactions.every(tx => tx.is_flagged)
  const toggleFlagOnSelection = () => {
    if (selectedIds.size === 0) return
    bulkFlagMutation.mutate({ ids: Array.from(selectedIds), isFlagged: !selectionAllFlagged })
  }
  const exportLabel = exporting
    ? t('transactions.exporting')
    : selectedIds.size > 0
      ? t('transactions.exportSelected', { count: selectedCount })
      : t('transactions.exportCsv')

  return (
    <div>
      <PageHeader
        section={t('transactions.section')}
        title={t('transactions.title')}
        action={
          <TransactionsPageActions
            month={{
              value: steppedMonth,
              onChange: handleMonthChange,
              locale: i18n.resolvedLanguage ?? i18n.language,
              prevLabel: t('transactions.monthPrevious'),
              nextLabel: t('transactions.monthNext'),
            }}
            view={{
              value: viewMode,
              onChange: (value) => {
                if (value === 'calendar' && filterAccountIds.length > 1) setFilterAccountIds([])
                if (value === 'calendar') setFilterLinkedCardIds([])
                setViewMode(value)
              },
              listLabel: t('transactions.listView'),
              calendarLabel: t('transactions.calendarView'),
            }}
            columnPicker={viewMode === 'list' ? <TransactionsColumnPicker state={grid} /> : null}
            exportLabel={exportLabel}
            exporting={exporting}
            onExport={handleExport}
            onAdd={canWrite ? () => { setEditingTx(null); setDialogOpen(true) } : undefined}
            onDuplicate={duplicableTx ? () => handleDuplicateTransaction(duplicableTx) : undefined}
            onTransfer={canWrite ? () => setTransferDialogOpen(true) : undefined}
            onScanReceipt={canWrite && documentAiEnabled ? () => setReceiptDialogOpen(true) : undefined}
            onRefresh={noAccounts ? undefined : () => {
              void refreshTransactionsView({
                viewMode,
                // The queue's count drives "mark all": after an import it
                // must be read again with the list, not left at its old value.
                // Only the list's result is awaited, so a slow count never
                // holds back the list's error.
                refetchList: onlyUnread
                  ? () => {
                      void refetchWorkspaceUnread()
                      return refetch()
                    }
                  : refetch,
                refetchCalendar,
                onError: (message) => toast.error(message),
              })
            }}
            refreshing={viewMode === 'calendar' ? calendarFetching : isFetching}
            testId="transactions-page-actions"
          />
        }
      />

      {/* Filters */}
      <TransactionsFilterBar
        searchInput={searchInput}
        onSearchChange={(v) => setSearchInput(v)}
        onSearchSubmit={(value) => {
          const trimmed = value.trim()
          // Tokenize submitted text. `#`-tokens become live tag filter
          // chips below the search bar (filtering applies immediately, no
          // Enter required). Non-`#` text remains as the free-text search
          // query (issue #88).
          const tokens = trimmed.split(/\s+/).filter(Boolean)
          const tags = tokens.filter(t => t.startsWith('#'))
          const text = tokens.filter(t => !t.startsWith('#')).join(' ')
          tags.forEach(addTagFilter)
          setSearchInput(text)
          setSearchQuery(text)
        }}
        filterAccountIds={filterAccountIds}
        onAccountIdsChange={(v) => { setFilterAccountIds(viewMode === 'calendar' ? v.slice(0, 1) : v); setPage(1) }}
        accountSelectionMode={viewMode === 'calendar' ? 'single' : 'multiple'}
        linkedCards={viewMode === 'list' ? linkedCardsList : []}
        filterLinkedCardIds={filterLinkedCardIds}
        onLinkedCardIdsChange={(v) => { setFilterLinkedCardIds(v); setPage(1) }}
        filterCategoryIds={filterCategoryIds}
        onCategoryIdsChange={(v) => { setFilterCategoryIds(v); setPage(1) }}
        filterUncategorized={filterUncategorized}
        onUncategorizedChange={(v) => { setFilterUncategorized(v); setPage(1) }}
        filterPayee={filterPayee}
        onPayeeChange={(v) => { setFilterPayee(v); setPage(1) }}
        filterGroupId={filterGroupId}
        onGroupIdChange={(v) => { setFilterGroupId(v); setPage(1) }}
        filterType={filterType}
        onTypeChange={(v) => { setFilterType(v); setPage(1) }}
        filterStatus={filterStatus}
        onStatusChange={(v) => { setFilterStatus(v); setPage(1) }}
        filterUnpaid={filterUnpaid}
        onUnpaidChange={(v) => { setFilterUnpaid(v); setPage(1) }}
        hideIgnored={hideIgnored}
        onHideIgnoredChange={handleHideIgnoredChange}
        filterFlag={filterFlag}
        onFlagFilterChange={handleFlagFilterChange}
        onlyUnread={onlyUnread}
        onOnlyUnreadChange={handleOnlyUnreadChange}
        // The calendar does not apply the review queue, so it is not offered
        // there; the state survives so the list gets it back.
        showUnreadFilter={viewMode === 'list'}
        filterReimbursement={filterReimbursement}
        onReimbursementChange={(v) => { setFilterReimbursement(v); setPage(1) }}
        filterFrom={filterFrom}
        filterTo={filterTo}
        onDateRangeChange={(from, to) => { setFilterFrom(from); setFilterTo(to); setPage(1) }}
        filterMinAmount={filterMinAmount}
        filterMaxAmount={filterMaxAmount}
        onAmountRangeChange={(min, max) => { setFilterMinAmount(min); setFilterMaxAmount(max); setPage(1) }}
        onClearAll={() => {
          setFilterFrom('')
          setFilterTo('')
          setFilterAccountIds([])
          setFilterLinkedCardIds([])
          setFilterCategoryIds([])
          setFilterUncategorized(false)
          setFilterPayee('')
          setFilterGroupId('')
          setFilterType('')
          setFilterStatus('')
          setFilterUnpaid(false)
          setFilterFlag('')
          setFilterReimbursement('')
          setFilterMinAmount('')
          setFilterMaxAmount('')
          handleHideIgnoredChange(false)
          setOnlyUnread(false)
          setSearchInput('')
          setSearchQuery('')
          clearTagFilters()
          setPage(1)
        }}
        accounts={accountsList ?? []}
        categories={categoriesList ?? []}
        referenceCategories={allCategoriesList}
        categoryGroups={categoryGroupsList ?? []}
        payees={payeesList ?? []}
        groups={allGroups ?? []}
      />
      {filterGroupId && (
        <div className="mb-4 flex flex-wrap items-center gap-1.5">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-primary/15 bg-primary/5 px-3 py-1 text-xs font-medium text-primary">
            {t('splitGroups.title')}: {filterGroup?.name ?? '…'}
            <button
              onClick={() => { setFilterGroupId(''); setPage(1) }}
              className="ms-0.5 text-primary/60 hover:text-primary"
              aria-label={t('transactions.clearGroupFilter')}
            >
              ×
            </button>
          </span>
        </div>
      )}
      {tagFilters.length > 0 && (
        <div className="mb-4 flex flex-wrap items-center gap-1.5">
          {tagFilters.map(tag => (
            <span
              key={tag}
              className="inline-flex items-center gap-1.5 rounded-full border border-primary/15 bg-primary/5 px-3 py-1 text-xs font-medium text-primary"
            >
              <span>{tag}</span>
              <button
                onClick={() => removeTagFilter(tag)}
                className="ms-0.5 text-primary/60 hover:text-primary"
                aria-label={`Remove ${tag} filter`}
              >
                <X size={12} />
              </button>
            </span>
          ))}
        </div>
      )}
      {isAccrual && (filterFrom || filterTo) && (
        <div className="mb-4 flex items-start gap-2 rounded-lg border border-border bg-muted/40 px-3 py-2 text-[11px] text-muted-foreground">
          <Info size={12} className="mt-0.5 shrink-0" />
          <span>{t('dashboard.accrualNote')}</span>
        </div>
      )}

      {viewMode === 'calendar' && (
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

      {/* Issue #636: inside the review queue, say how many rows are left and
          offer the one-click way out of it. */}
      {viewMode === 'list' && onlyUnread && !noAccounts && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-200 bg-sky-50/60 px-3 py-2 dark:border-sky-500/30 dark:bg-sky-500/10">
          <p className="text-xs font-medium text-sky-800 dark:text-sky-200">
            {t('transactions.unreadCount', { count: transactionTotal ?? 0 })}
            {data && workspaceUnread !== undefined && workspaceUnread > (transactionTotal ?? 0) && (
              <span className="ms-2 font-normal">
                {t('transactions.unreadOutsideFilters', { count: workspaceUnread - (transactionTotal ?? 0) })}
              </span>
            )}
          </p>
          <Button
            size="sm"
            variant="outline"
            // The label carries the count, so on a phone it takes the whole
            // row and wraps instead of running past the banner's edge.
            className="h-auto min-h-9 w-full whitespace-normal py-1.5 text-center sm:w-auto"
            onClick={() => markAllReadMutation.mutate(currentWorkspace?.id)}
            // The action clears the whole workspace, not the filtered list:
            // it says how many rows that is, and with none there is nothing
            // to clear.
            disabled={!canWrite || markAllReadMutation.isPending || !workspaceUnread}
          >
            <CheckCheck className="me-1.5 h-4 w-4" />
            {markAllReadMutation.isPending
              ? t('transactions.markAllReadPending')
              : t('transactions.markAllRead', { count: workspaceUnread ?? 0 })}
          </Button>
        </div>
      )}

      {/* Table / Mobile Cards */}
      {viewMode === 'list' && (
      <div
        className={cn(
          'mb-4',
          !dayBlocks && 'bg-card rounded-xl border border-border shadow-sm overflow-hidden',
          // The bulk bar floats over the end of the list: without pagination,
          // which makes room for it, the room goes here, after the totals.
          isMobile && selectedIds.size > 0 && (data?.total ?? 0) <= 10 && 'pb-20',
        )}
      >
        {isLoading ? (
          <div className="p-6 space-y-3">
            {Array.from({ length: 5 }).map((_, i) => (
              <Skeleton key={i} className="h-14 w-full" />
            ))}
          </div>
        ) : isMobile ? (
          /* ── Mobile card view: grouped by date ── */
          // With rows, each day is a card of its own.
          <div className="flex flex-col gap-3.5">
            {groupedByDate.map((group) => (
              <MobileDayGroup key={group.date} date={group.date} locale={dateLocale}>
                {group.items.map((tx) => {
                  const leg = tx.transfer_leg
                  const highlighted = tx.id === highlightId || (!!leg && leg.id === highlightId)
                  const rowProps = {
                    tx,
                    account: tx.account_id ? accountById.get(tx.account_id) : undefined,
                    selected: selectedIds.has(tx.id),
                    selectable: canWrite && !tx.is_shared,
                    selecting: selectedIds.size > 0,
                    canWrite,
                    highlighted,
                    highlightedRowRef: highlighted ? highlightedRowRef : undefined,
                    locale,
                    dateLocale,
                    userCurrency,
                    showUnread: true,
                    onSelect: toggleSelect,
                    onClick: openFromCard,
                  }
                  return leg ? (
                    <MobileTransferRow
                      key={tx.id}
                      {...rowProps}
                      leg={leg}
                      legAccount={leg.account_id ? accountById.get(leg.account_id) : undefined}
                      groupNameById={groupNameById}
                    />
                  ) : (
                    <MobileTransactionRow
                      key={tx.id}
                      {...rowProps}
                      groupName={tx.group_id ? groupNameById.get(tx.group_id) : undefined}
                    />
                  )
                })}
              </MobileDayGroup>
            ))}
            {filteredItems.length === 0 && (
              <div className="text-center py-16 text-muted-foreground">
                {t('transactions.noResults')}
              </div>
            )}
          </div>
        ) : (
          /* ── Desktop table view ── */
          <div className="overflow-x-auto">
          <Table style={{ tableLayout: 'fixed' }}>
            <TableHeader>
              <TableRow className="border-b border-border hover:bg-transparent">
                <TableHead style={{ width: 40, minWidth: 40 }} className="py-3 ps-4 pe-0">
                  {canWrite && (
                    <input
                      type="checkbox"
                      checked={allSelected}
                      ref={(el) => { if (el) el.indeterminate = someSelected }}
                      onChange={toggleSelectAll}
                      className="h-4 w-4 rounded border-border accent-primary cursor-pointer"
                    />
                  )}
                </TableHead>
                {grid.visibleColumns.map(renderHeaderCell)}
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredItems.map((tx) => (
                <ContextMenu key={`${tx.id}:${menuEpoch}`}>
                  <ContextMenuTrigger asChild disabled={!canWrite || tx.is_shared}>
                    <TableRow
                      ref={tx.id === highlightId ? highlightedRowRef : undefined}
                      onContextMenu={() => {
                        if (canWrite && !tx.is_shared && !selectedIds.has(tx.id)) {
                          setSelectedIds(new Set([tx.id]))
                          setLastSelectedId(tx.id)
                        }
                      }}
                      className={`hover:bg-muted border-b border-border last:border-0 ${
                        selectedIds.has(tx.id) ? 'bg-primary/5' : ''
                      } ${tx.is_shared || !canWrite ? 'cursor-default' : 'cursor-pointer'}`}
                      onClick={() => {
                        if (tx.is_shared) {
                          // Owned by another user — view in the group context instead.
                          if (tx.group_id) navigate(`/groups/${tx.group_id}`)
                          return
                        }
                        if (!canWrite) return
                        openTransaction(tx)
                      }}
                    >
                      <TableCell style={{ width: 40, minWidth: 40 }} className="py-2.5 ps-4 pe-0">
                        {/* Bulk operations are scoped to user.id so they
                            silently skip shared rows — hide the checkbox
                            on those to avoid the dead-end UX. */}
                        {canWrite && !tx.is_shared && (
                          <input
                            type="checkbox"
                            checked={selectedIds.has(tx.id)}
                            onChange={() => {}}
                            onClick={(e) => {
                              e.stopPropagation()
                              toggleSelect(tx.id, e.shiftKey)
                            }}
                            className="h-4 w-4 rounded border-border accent-primary cursor-pointer"
                          />
                        )}
                      </TableCell>
                      {grid.visibleColumns.map(col => renderBodyCell(col, tx))}
                    </TableRow>
                  </ContextMenuTrigger>
                  <ContextMenuPortal>
                    <ContextMenuContent className="w-64">
                      <ContextMenuItem
                        disabled={!canOpenLinkDialog}
                        onSelect={() => setLinkTransferDialogOpen(true)}
                      >
                        <ArrowLeftRight className="me-2 h-4 w-4" />
                        {t('transactions.linkAsTransfer')}
                      </ContextMenuItem>

                      <ContextMenuSub>
                        <ContextMenuSubTrigger>
                          <TagIcon className="me-2 h-4 w-4" />
                          {t('transactions.selectCategory')}
                        </ContextMenuSubTrigger>
                        <ContextMenuPortal>
                          <ContextMenuSubContent className="w-64 p-0">
                            {/* A text field inside a Radix menu would have its arrow keys
                                and typing (typeahead) handled as menu navigation, so keep
                                the key events inside the picker. Escape still closes the
                                menu, as it is handled on the document. */}
                            <div onKeyDown={(e) => e.stopPropagation()}>
                              <CategoryPicker
                                value={null}
                                onChange={(categoryId) => {
                                  bulkCategorizeMutation.mutate({ ids: Array.from(selectedIds), categoryId: categoryId || null })
                                  // Radix's context menu can't be closed from outside and
                                  // picker rows are not menu items, so remount it to dismiss.
                                  setMenuEpoch((n) => n + 1)
                                }}
                                categories={categoriesList ?? []}
                                groups={categoryGroupsList ?? []}
                                allowNone
                                autoFocus
                              />
                            </div>
                          </ContextMenuSubContent>
                        </ContextMenuPortal>
                      </ContextMenuSub>

                      {groupsOn && (
                        <ContextMenuItem onSelect={() => setBulkAddToGroupOpen(true)}>
                          <Users className="me-2 h-4 w-4" />
                          {t('transactions.addToGroup')}
                        </ContextMenuItem>
                      )}

                      <ContextMenuItem
                        disabled={bulkFlagMutation.isPending}
                        onSelect={toggleFlagOnSelection}
                      >
                        <Flag className="me-2 h-4 w-4" />
                        {selectionAllFlagged ? t('transactions.unflagAction') : t('transactions.flagAction')}
                      </ContextMenuItem>

                      <ContextMenuItem onSelect={handleFocusTagInput}>
                        <TagIcon className="me-2 h-4 w-4" />
                        {t('transactions.bulkAddTags')}
                      </ContextMenuItem>

                      {reimbursableTx && reimbursableTx.reimbursement_role !== 'counterpart' && (
                        <ContextMenuItem onSelect={() => setReimbursementTarget({ tx: reimbursableTx, mode: 'counterparts' })}>
                          <Undo2 className="me-2 h-4 w-4" />
                          {t('reimbursements.addReimbursements')}
                        </ContextMenuItem>
                      )}
                      {reimbursableTx && reimbursableTx.reimbursement_role !== 'anchor' && (
                        <ContextMenuItem onSelect={() => setReimbursementTarget({ tx: reimbursableTx, mode: 'anchors' })}>
                          <Undo2 className="me-2 h-4 w-4 rotate-180" />
                          {t('reimbursements.linkAsReimbursement')}
                        </ContextMenuItem>
                      )}

                      {canOpenAssetLink && (
                        <ContextMenuItem onSelect={openAssetLink}>
                          <Coins className="me-2 h-4 w-4" />
                          {assetLinkLabel}
                        </ContextMenuItem>
                      )}

                      {selectedSingleTx && rulesOn && (
                        <ContextMenuItem onSelect={() => handleCreateRuleFromTransaction(selectedSingleTx)}>
                          <SlidersHorizontal className="me-2 h-4 w-4" />
                          {t('transactions.createRule')}
                        </ContextMenuItem>
                      )}

                      {selectedSingleTx && recurringOn && !selectedSingleTx.transfer_pair_id
                        && !selectedSingleTx.recurring_transaction_id && (
                        <ContextMenuItem onSelect={() => setRecurringSource(selectedSingleTx)}>
                          <Repeat className="me-2 h-4 w-4" />
                          {t('transactions.makeRecurring')}
                        </ContextMenuItem>
                      )}

                      <ContextMenuSeparator />
                      <ContextMenuItem
                        variant="destructive"
                        disabled={bulkDeleteMutation.isPending}
                        onSelect={() => setBulkDeleteConfirmOpen(true)}
                      >
                        <Trash2 className="me-2 h-4 w-4" />
                        {t('common.delete')}
                      </ContextMenuItem>
                    </ContextMenuContent>
                  </ContextMenuPortal>
                </ContextMenu>
              ))}
              {filteredItems.length === 0 && (
                <TableRow>
                  <TableCell colSpan={grid.visibleColumns.length + 1} className="text-center py-16 text-muted-foreground">
                    {t('transactions.noResults')}
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
          </div>
        )}
        {/* Filtered summary (issue #185): income / expenses / net across
            ALL rows matching the active filters — not just this page. */}
        {!isLoading && data?.summary && filteredItems.length > 0 && (
          <div
            className={cn(
              'flex flex-col sm:flex-row flex-wrap sm:items-center gap-x-5 gap-y-1 px-4 py-2.5',
              dayBlocks ? cn(MOBILE_LIST_CARD, 'mt-3.5') : 'border-t border-border bg-muted/30',
            )}
          >
            {/* Mobile: count + saldo on first line */}
            <div className="flex items-center justify-between sm:hidden">
              <span className="text-xs text-muted-foreground">
                {t('transactions.summaryCount', { count: transactionTotal })}
              </span>
              <span className="flex items-baseline gap-1.5 text-xs">
                <span className="text-muted-foreground">{t('transactions.summaryNet')}</span>
                <span
                  className={`text-sm font-bold tabular-nums ${
                    data.summary.net >= 0 ? 'text-emerald-600' : 'text-rose-500'
                  }`}
                >
                  {mask(formatCurrency(data.summary.net, data.summary.currency, locale))}
                </span>
              </span>
            </div>
            {/* Mobile: receitas + despesas on second line */}
            <div className="flex items-center justify-between sm:hidden">
              <span className="flex items-baseline gap-1.5 text-xs">
                <span className="text-muted-foreground">{t('transactions.summaryIncome')}</span>
                <span className="text-sm font-semibold tabular-nums text-emerald-600">
                  {mask(formatCurrency(data.summary.income, data.summary.currency, locale))}
                </span>
              </span>
              <span className="flex items-baseline gap-1.5 text-xs">
                <span className="text-muted-foreground">{t('transactions.summaryExpenses')}</span>
                <span className="text-sm font-semibold tabular-nums text-rose-500">
                  {mask(formatCurrency(data.summary.expense, data.summary.currency, locale))}
                </span>
              </span>
            </div>
            {/* Mobile: excluido on third line */}
            {data.summary.excluded > 0 && (
              <span className="flex items-baseline gap-1.5 text-xs sm:hidden">
                <span className="text-muted-foreground">{t('transactions.summaryExcluded')}</span>
                <span className="text-sm font-semibold tabular-nums text-muted-foreground">
                  {mask(formatCurrency(data.summary.excluded, data.summary.currency, locale))}
                </span>
              </span>
            )}
            {/* Desktop: original horizontal layout */}
            <span className="me-auto text-xs text-muted-foreground hidden sm:inline">
              {t('transactions.summaryCount', { count: transactionTotal })}
            </span>
            {data.summary.excluded > 0 && (
              <span className="hidden sm:flex items-baseline gap-1.5 text-xs">
                <span className="text-muted-foreground">{t('transactions.summaryExcluded')}</span>
                <span className="text-sm font-semibold tabular-nums text-muted-foreground">
                  {mask(formatCurrency(data.summary.excluded, data.summary.currency, locale))}
                </span>
              </span>
            )}
            <span className="hidden sm:flex items-baseline gap-1.5 text-xs">
              <span className="text-muted-foreground">{t('transactions.summaryIncome')}</span>
              <span className="text-sm font-semibold tabular-nums text-emerald-600">
                {mask(formatCurrency(data.summary.income, data.summary.currency, locale))}
              </span>
            </span>
            <span className="hidden sm:flex items-baseline gap-1.5 text-xs">
              <span className="text-muted-foreground">{t('transactions.summaryExpenses')}</span>
              <span className="text-sm font-semibold tabular-nums text-rose-500">
                {mask(formatCurrency(data.summary.expense, data.summary.currency, locale))}
              </span>
            </span>
            <span className="hidden sm:flex items-baseline gap-1.5 text-xs">
              <span className="text-muted-foreground">{t('transactions.summaryNet')}</span>
              <span
                className={`text-sm font-bold tabular-nums ${
                  data.summary.net >= 0 ? 'text-emerald-600' : 'text-rose-500'
                }`}
              >
                {mask(formatCurrency(data.summary.net, data.summary.currency, locale))}
              </span>
            </span>
          </div>
        )}
      </div>
      )}

      {/* Pagination */}
      {viewMode === 'list' && data && data.total > 10 && (
        <div className={`flex flex-col sm:flex-row items-center justify-between gap-4 py-4 ${selectedIds.size > 0 ? 'pb-20' : ''}`}>
          <div className="hidden sm:block w-32" />
          {totalPages > 1 ? (
            <div className="flex items-center justify-center gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={page <= 1}
                onClick={() => setPage(page - 1)}
              >
                {t('transactions.previous')}
              </Button>
              <span className="text-sm text-muted-foreground">
                {page} / {totalPages}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={page >= totalPages}
                onClick={() => setPage(page + 1)}
              >
                {t('transactions.next')}
              </Button>
            </div>
          ) : (
            <div className="hidden sm:block" />
          )}

          <div className="flex items-center gap-2">
            <span className="text-xs text-muted-foreground">{t('common.rowsPerPage', 'Rows per page')}</span>
            <Select
              value={String(limit)}
              onValueChange={(val) => {
                const nextLimit = Number(val)
                setLimit(nextLimit)
                setPage(1)
                try {
                  localStorage.setItem('securo.transactions.pageSize', String(nextLimit))
                } catch {
                  // ignored
                }
              }}
            >
              <SelectTrigger className="w-[70px] h-8 text-xs">
                <SelectValue placeholder={limit} />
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
      {/* Bulk Action Bar — aligned with the main content area: clears the
          fixed sidebar on lg+ and matches the page's max-w-7xl + p-6 wrapper
          so the bar visually sits over the transactions list, not the
          full viewport. The left offset follows the sidebar's real
          collapsed state (240px expanded / 64px collapsed) so it stays
          centered when the nav is collapsed (issue #1027). */}
      {viewMode === 'list' && selectedIds.size > 0 && (
        <div className={cn(
          "fixed bottom-0 start-0 end-0 z-50",
          "transition-[left] duration-300 ease-in-out motion-reduce:transition-none",
          sidebarCollapsed ? 'lg:start-16' : 'lg:start-60',
        )}>
        <div className="mx-auto max-w-7xl px-3 md:px-6 pb-4 md:pb-6">
          <div className="flex items-stretch gap-1.5 bg-card border border-border shadow-xl rounded-2xl p-2 transition-all duration-500">
            <MobileBulkSelectionActions
              selectedCount={selectedCount}
              categoryValue={bulkCategory}
              categories={categoriesList ?? []}
              categoryGroups={categoryGroupsList ?? []}
              categoryPending={bulkCategorizeMutation.isPending}
              groupPending={bulkAddToGroupMutation.isPending}
              tagInput={bulkTagInput}
              addTagsPending={bulkAddTagsMutation.isPending}
              removeTagsPending={bulkRemoveTagsMutation.isPending}
              transferDisabled={!canOpenLinkDialog}
              transferTitle={linkDisabledTooltip ?? t('transactions.linkAsTransfer')}
              onCategoryChange={(next) => {
                setBulkCategory(next)
                if (next) bulkCategorizeMutation.mutate({ ids: Array.from(selectedIds), categoryId: next })
              }}
              onOpenGroup={groupsOn ? () => setBulkAddToGroupOpen(true) : undefined}
              onOpenAssetLink={canOpenAssetLink ? openAssetLink : undefined}
              assetLinkLabel={assetLinkLabel}
              allFlagged={selectionAllFlagged}
              flagPending={bulkFlagMutation.isPending}
              onToggleFlag={toggleFlagOnSelection}
              onOpenTransfer={() => setLinkTransferDialogOpen(true)}
              onCreateRule={rulesOn && selectedSingleTx && !selectedSingleTx.is_shared
                ? () => handleCreateRuleFromTransaction(selectedSingleTx)
                : undefined}
              onTagInputChange={setBulkTagInput}
              onAddTags={(tags) => bulkAddTagsMutation.mutate({ ids: Array.from(selectedIds), tags })}
              onRemoveTags={(tags) => bulkRemoveTagsMutation.mutate({ ids: Array.from(selectedIds), tags })}
              onBulkDelete={() => setBulkDeleteConfirmOpen(true)}
              onClear={() => { setSelectedIds(new Set()); setBulkCategory(''); setBulkTagInput('') }}
            />

            <div className="hidden w-full items-center gap-1.5 sm:flex">
            {/* Selection count + net total — stacked vertically so the
                sum (issue #185) adds no horizontal width to an already
                crowded bar. The sum is hidden below sm where only the
                count pill shows. */}
            <div className="flex items-center gap-2.5 ps-3 pe-4 whitespace-nowrap">
              <span className="inline-flex items-center justify-center size-6 rounded-full bg-primary/10 text-primary text-xs font-semibold shrink-0">
                {selectedCount}
              </span>
              <div className="hidden sm:flex flex-col leading-tight">
                <span className="text-[11px] font-medium text-muted-foreground">
                  {t('transactions.selected')}
                </span>
                <span
                  className={`text-sm font-bold tabular-nums ${
                    selectedNet >= 0 ? 'text-emerald-600' : 'text-rose-500'
                  }`}
                >
                  {mask(
                    ltrAmount(`${selectedNet >= 0 ? '+' : '−'}${formatCurrency(
                      Math.abs(selectedNet),
                      userCurrency,
                      locale,
                    )}`),
                  )}
                </span>
              </div>
            </div>

            <div className="w-px bg-border/60 self-stretch" />

            {/* Categorize — fires on selection, no separate Apply button */}
            <CategorySelect
              key={bulkCategory}
              value={bulkCategory}
              onChange={(next) => {
                setBulkCategory(next)
                if (next) {
                  bulkCategorizeMutation.mutate({ ids: Array.from(selectedIds), categoryId: next })
                }
              }}
              categories={categoriesList ?? []}
              groups={categoryGroupsList ?? []}
              placeholder={t('transactions.selectCategory')}
              disabled={bulkCategorizeMutation.isPending}
              className="w-44 md:w-56 min-w-16 shrink h-auto py-2 border-transparent bg-transparent hover:bg-muted/60 focus:bg-muted/60 focus-visible:ring-0"
              contentProps={{ side: 'top', sideOffset: 8 }}
            />

            <div className="w-px bg-border/60 self-stretch" />

            {/* Labels show only where they fit beside the open sidebar in the
                longer languages: the short ones from xl, the long from 2xl. */}
            {/* Add to group — opens a dialog to configure share type and
                members. Mirrors the per-tx splits options (issue #156). */}
            {groupsOn && (
              <Hint label={t('transactions.addToGroup')}>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={bulkAddToGroupMutation.isPending}
                  onClick={() => setBulkAddToGroupOpen(true)}
                  aria-label={t('transactions.addToGroup')}
                  className="h-8 px-3 shrink-0 text-sm"
                >
                  <Users size={15} className="xl:me-1.5" />
                  <span className="hidden xl:inline">{t('transactions.addToGroup')}</span>
                </Button>
              </Hint>
            )}

            <div className="w-px bg-border/60 self-stretch" />

            <Hint label={selectionAllFlagged ? t('transactions.unflagAction') : t('transactions.flagAction')}>
              <Button
                size="sm"
                variant="ghost"
                disabled={bulkFlagMutation.isPending}
                onClick={toggleFlagOnSelection}
                aria-label={selectionAllFlagged ? t('transactions.unflagAction') : t('transactions.flagAction')}
                className="h-8 px-3 shrink-0 text-sm"
              >
                {/* Icon only at every width: with Create Rule showing for a
                    single row, a label here pushes Delete out of the bar.
                    The hint and aria-label carry the name. */}
                <Flag size={15} className={cn(selectionAllFlagged && 'fill-current text-amber-600 dark:text-amber-400')} />
              </Button>
            </Hint>

            <div className="w-px bg-border/60 self-stretch" />

            {/* Add tags inline */}
            <div
              className={`flex min-w-0 items-center gap-1 px-1 rounded-xl transition-all duration-300 ${
                isBulkBarPulsing ? 'ring-2 ring-primary ring-offset-2 scale-[1.05] bg-primary/5' : ''
              }`}>
              <input
                ref={bulkTagInputRef}
                type="text"
                value={bulkTagInput}
                onChange={(e) => setBulkTagInput(e.target.value)}
                placeholder={t('transactions.addTagsPlaceholder')}
                className="rounded-lg px-2.5 py-2 text-sm bg-transparent text-foreground placeholder:text-muted-foreground/70 focus:outline-none focus:bg-muted/60 w-28 md:w-40 min-w-20 shrink"
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && bulkTagInput.trim()) {
                    e.preventDefault()
                    const tagList = bulkTagInput.trim().split(/[\s,]+/).filter(Boolean)
                    bulkAddTagsMutation.mutate({ ids: Array.from(selectedIds), tags: tagList })
                  }
                }}
              />
              <Hint label={t('transactions.bulkAddTags')}>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={!bulkTagInput.trim() || bulkAddTagsMutation.isPending}
                  onClick={() => {
                    const tagList = bulkTagInput.trim().split(/[\s,]+/).filter(Boolean)
                    if (tagList.length === 0) return
                    bulkAddTagsMutation.mutate({ ids: Array.from(selectedIds), tags: tagList })
                  }}
                  className="h-8 w-8 px-0 shrink-0"
                  aria-label={t('transactions.bulkAddTags')}
                >
                  <Check size={15} />
                </Button>
              </Hint>
              <Hint label={t('transactions.bulkRemoveTags', 'Remove tags')}>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={!bulkTagInput.trim() || bulkRemoveTagsMutation.isPending}
                  onClick={() => {
                    const tagList = bulkTagInput.trim().split(/[\s,]+/).filter(Boolean)
                    if (tagList.length === 0) return
                    bulkRemoveTagsMutation.mutate({ ids: Array.from(selectedIds), tags: tagList })
                  }}
                  className="h-8 w-8 px-0 shrink-0"
                  aria-label={t('transactions.bulkRemoveTags', 'Remove tags')}
                >
                  <X size={15} />
                </Button>
              </Hint>
            </div>

            <div className="w-px bg-border/60 self-stretch" />

            {/* Link transfer */}
            <Hint label={linkDisabledTooltip ?? t('transactions.linkAsTransfer')}>
              <Button
                size="sm"
                variant="ghost"
                disabled={!canOpenLinkDialog}
                aria-label={t('transactions.linkAsTransfer')}
                aria-description={linkDisabledTooltip}
                onClick={() => setLinkTransferDialogOpen(true)}
                className="h-8 px-3 shrink-0 text-sm"
              >
                <ArrowLeftRight size={15} className="2xl:me-1.5" />
                <span className="hidden 2xl:inline">{t('transactions.linkAsTransfer')}</span>
              </Button>
            </Hint>

            <div className="w-px bg-border/60 self-stretch" />

            {/* Link to a holding: icon only, like the flag, to leave Delete room */}
            {assetsOn && (
              <>
                <Hint label={assetLinkLabel}>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={!canOpenAssetLink}
                    onClick={openAssetLink}
                    aria-label={assetLinkLabel}
                    className="h-8 px-3 shrink-0 text-sm"
                  >
                    <Coins size={15} />
                  </Button>
                </Hint>

                <div className="w-px bg-border/60 self-stretch" />
              </>
            )}

            {/* Create Rule — only when exactly one non-shared transaction is selected */}
            {rulesOn && selectedIds.size === 1 && (() => {
              const selectedTx = filteredItems.find(tx => selectedIds.has(tx.id))
              if (!selectedTx || selectedTx.is_shared) return null
              return (
                <Hint label={t('transactions.createRule')}>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => handleCreateRuleFromTransaction(selectedTx)}
                    className="h-8 px-3 shrink-0 text-sm"
                    aria-label={t('transactions.createRule')}
                  >
                    <SlidersHorizontal size={15} className="2xl:me-1.5" />
                    <span className="hidden 2xl:inline">{t('transactions.createRule')}</span>
                  </Button>
                </Hint>
              )
            })()}

            {/* Bulk Delete */}
            <Hint label={t('common.delete')}>
              <Button
                size="sm"
                variant="destructive"
                onClick={() => setBulkDeleteConfirmOpen(true)}
                disabled={bulkDeleteMutation.isPending}
                className="h-8 px-3 shrink-0 text-sm"
                aria-label={t('common.delete')}
              >
                <Trash2 size={15} className="xl:me-1.5" />
                <span className="hidden xl:inline">{t('common.delete')}</span>
              </Button>
            </Hint>

            <div className="ms-auto" />

            {/* Close */}
            <Hint label={t('common.close', 'Close')}>
              <button
                onClick={() => { setSelectedIds(new Set()); setBulkCategory(''); setBulkTagInput('') }}
                className="text-muted-foreground hover:text-foreground p-2 shrink-0 self-center rounded-lg hover:bg-muted/60"
                aria-label={t('common.close', 'Close')}
              >
                <X size={16} />
              </button>
            </Hint>
            </div>
          </div>
        </div>
      </div>
      )}

      {/* Bulk Add-to-Group Dialog */}
      <BulkAddToGroupDialog
        open={bulkAddToGroupOpen}
        onClose={() => setBulkAddToGroupOpen(false)}
        selectedCount={selectedCount}
        onSubmit={(payload) =>
          bulkAddToGroupMutation.mutate({ ids: Array.from(selectedIds), payload })
        }
        isPending={bulkAddToGroupMutation.isPending}
      />

      {/* Link Transfer Dialog */}
      <LinkTransferDialog
        open={linkTransferDialogOpen}
        onClose={() => setLinkTransferDialogOpen(false)}
        debit={linkablePair?.debit ?? null}
        credit={linkablePair?.credit ?? null}
        anchor={linkAnchor}
        accounts={accountsList ?? []}
        onConfirm={(debitId, creditId) => {
          linkTransferMutation.mutate([debitId, creditId])
        }}
        onCreateCounterpart={(anchorId, toAccountId) => {
          createCounterpartMutation.mutate({ anchorId, toAccountId })
        }}
        loading={linkTransferMutation.isPending || createCounterpartMutation.isPending}
      />

      <ReimbursementDialog
        open={reimbursementTarget != null}
        onClose={() => setReimbursementTarget(null)}
        transaction={reimbursementTarget?.tx ?? null}
        mode={reimbursementTarget?.mode ?? 'counterparts'}
        accounts={accountsList ?? []}
      />

      {assetsOn && (
        <AssetIncomeLinkDialog
          open={assetLinkTarget != null}
          onClose={() => setAssetLinkTarget(null)}
          transaction={assetLinkTarget}
        />
      )}
      {assetsOn && (
        <BulkAssetLinkDialog
          open={bulkAssetLinkOpen}
          onClose={() => setBulkAssetLinkOpen(false)}
          onLinked={(noRate) => setSelectedIds(new Set(noRate))}
          transactions={selectedRows}
        />
      )}

      {/* Transfer Dialog */}
      {documentAiEnabled && <ReceiptScanDialog open={receiptDialogOpen} onOpenChange={setReceiptDialogOpen} />}
      <TransferDialog
        open={transferDialogOpen}
        onClose={() => setTransferDialogOpen(false)}
        accounts={accountsList ?? []}
        onSave={(data) => transferMutation.mutate(data)}
        loading={transferMutation.isPending}
      />

      {/* Add/Edit Dialog */}
      <TransactionDialog
        open={dialogOpen}
        returnFocusRef={editorReturnFocus}
        onClose={closeTransactionDialog}
        transaction={editingTx}
        duplicateDraft={duplicateDraft}
        defaultAccountId={newTransactionAccountId}
        formResetKey={formResetKey}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        accounts={accountsList ?? []}
        recurringMatch={
          editingTx?.recurring_transaction_id
            ? recurringById.get(editingTx.recurring_transaction_id)
            : undefined
        }
        onSave={handleTransactionSave}
        onDelete={editingTx ? (applyTo) => deleteMutation.mutate({ id: editingTx.id, applyTo }) : undefined}
        onUnlinkTransfer={(pairId) => unlinkTransferMutation.mutate(pairId)}
        onIgnoreChanged={invalidateAfterTxMutation}
        onCreateRule={(tx) => {
          setDialogOpen(false)
          setEditingTx(null)
          handleCreateRuleFromTransaction(tx)
        }}
        // Phones only: the desktop table offers this on its context menu.
        // Like the rule action, it leaves the editor for the next form.
        onMakeRecurring={
          isMobile && editingTx && canWrite && recurringOn && !editingTx.is_shared
            && !editingTx.virtual && !editingTx.transfer_pair_id
            && !editingTx.recurring_transaction_id
            ? (tx) => {
                recurringReturnFocus.current = editorReturnFocus.current
                closeTransactionDialog()
                setRecurringSource(tx)
              }
            : undefined
        }
        // Same rule as opening: a viewer cannot write the marker, and a shared
        // row belongs to another workspace (issues #636, #2039).
        onMarkUnread={editingTx && canWrite && !editingTx.is_shared ? () => {
          markUnreadMutation.mutate({ id: editingTx.id, workspaceId: currentWorkspace?.id })
          closeTransactionDialog()
        } : undefined}
        // Wait for every read call sent for this row, so none can land after
        // this one and clear the marker again.
        markUnreadDisabled={
          (!!editingTx && pendingReadIds.includes(editingTx.id)) || markUnreadMutation.isPending
        }
        loading={createMutation.isPending || updateMutation.isPending || deleteMutation.isPending || unlinkTransferMutation.isPending}
        error={createMutation.error || updateMutation.error ? extractApiError(createMutation.error || updateMutation.error) : null}
        isSynced={editingTx?.source === 'sync'}
      />

      <Dialog
        open={isTransferCategoryPromptOpen}
        onOpenChange={(open) => {
          if (!open) setPendingTransferCategoryUpdate(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('transactions.confirmTransferCategoryTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {t('transactions.confirmTransferCategoryDesc')}
          </p>
          <DialogFooter className="flex-col sm:flex-row sm:flex-wrap sm:justify-end gap-2">
            <Button
              className="w-full sm:w-auto"
              variant="outline"
              onClick={() => setPendingTransferCategoryUpdate(null)}
            >
              {t('common.cancel')}
            </Button>
            <Button
              className="w-full sm:w-auto"
              variant="outline"
              onClick={() => submitPendingTransferCategoryUpdate(false)}
              disabled={updateMutation.isPending}
            >
              {t('transactions.confirmTransferCategorySingle')}
            </Button>
            <Button
              className="w-full sm:w-auto"
              onClick={() => submitPendingTransferCategoryUpdate(true)}
              disabled={updateMutation.isPending}
            >
              {updateMutation.isPending
                ? t('common.loading')
                : t('transactions.confirmTransferCategoryBoth')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Bulk Delete confirmation */}
      <Dialog open={bulkDeleteConfirmOpen} onOpenChange={setBulkDeleteConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('transactions.bulkDeleteTitle', { count: selectedCount })}</DialogTitle>
            <DialogDescription>
              {t('transactions.bulkDeleteDescription')}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setBulkDeleteConfirmOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => bulkDeleteMutation.mutate({ ids: Array.from(selectedIds) })}
              disabled={bulkDeleteMutation.isPending}
            >
              {bulkDeleteMutation.isPending ? t('common.loading') : t('common.delete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Create Rule from Transaction Dialog */}
      <RuleDialog
        key={createRuleOpen ? 'rule-open' : 'rule-closed'}
        open={createRuleOpen}
        onClose={() => { setCreateRuleOpen(false); setCreateRuleInitialData(undefined) }}
        rule={null}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        accounts={accountsList ?? []}
        payees={payeesList ?? []}
        onSave={(data) => createRuleMutation.mutate(data as Omit<Rule, 'id' | 'user_id'>)}
        loading={createRuleMutation.isPending}
        initialData={createRuleInitialData}
      />

      {/* Recurring bill filled from the selected row (issue #429) */}
      <MakeRecurringDialog
        transaction={recurringSource}
        accounts={accountsList ?? []}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        onClose={() => setRecurringSource(null)}
      />
    </div>
  )
}
