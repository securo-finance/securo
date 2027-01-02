import { useState, useEffect, useMemo, useRef } from 'react'
import { getAccountName } from '@/lib/account-utils'
import { useParams, Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDisplayLocaleSettled, useDateLocale } from '@/hooks/use-display-locale'
import { useQuery, useQueries, useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { format, addDays, addMonths, parseISO } from 'date-fns'
import { accounts, connections, dashboard, transactions, goals as goalsApi, categories as categoriesApi, categoryGroups as categoryGroupsApi } from '@/lib/api'
import { localDateString } from '@/lib/date-utils'
import { applyTransactionToBalance, cyclesAfterNewestBill, excludeMaterializedProjections, monthsWithoutBill, mergeRunningBalances, runningBalanceChartFrom, transactionAmountForBalance } from '@/lib/account-detail-utils'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import { isTransferTransaction } from '@/lib/transaction-transfer'
import { billNotice, isBillCovered } from '@/lib/card-bill-status'
import { closeDateForBill, isOpenCycleWindow } from '@/lib/credit-card-cycle'
import { toast } from 'sonner'
import type { AccountCard, BillSettlement, CreditCardBill, ProjectedTransaction, Transaction, TransactionApplyScope, GoalAllocationInput } from '@/types'
import { pocketAvailable, sumPocketAmounts } from '@/lib/pocket-allocation-utils'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { Button } from '@/components/ui/button'
import { ArrowLeft, ArrowLeftRight, CalendarClock, ChevronLeft, ChevronRight, Clock, CreditCard, EyeClosed, HelpCircle, Paperclip, Pencil, Plus, Scale, Users, X } from 'lucide-react'
import { cn } from '@/lib/utils'
import { MobileTransactionRow } from '@/components/mobile-transaction-row'
import { MobileDayGroup } from '@/components/mobile-day-group'
import { useGroupNames } from '@/hooks/use-group-names'
import { MOBILE_LIST_CARD } from '@/lib/mobile-list-card'
import { transactionDescription } from '@/lib/transaction-description'
import { listDate } from '@/lib/list-date'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { CategoryIcon } from '@/components/category-icon'
import { CategorySplitBadge, TransactionCategoryIcon } from '@/components/category-lines-display'
import { isSplitByCategory, projectedSplitSource } from '@/lib/category-lines'
import { ProjectedTransactionBadge } from '@/components/projected-transaction-badge'
import { TransactionDialog, type TransactionSavePayload } from '@/components/transaction-dialog'
import { extractApiError } from '@/lib/api-errors'
import { isConnectionBusy } from '@/lib/sync-failure'
import { TransferDialog } from '@/components/transfer-dialog'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Hint } from '@/components/ui/tooltip'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useIsMobile } from '@/hooks/use-mobile'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useCreateTransaction } from '@/hooks/use-create-transaction'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'
import { formatAmountInput, formatCompactCurrency, formatCurrency, formatPercent } from '@/lib/format'
import { AmountField } from '@/components/amount-field'
import { BalanceAdjustmentDialog } from '@/components/balance-adjustment-dialog'
import { amountText, readAmount, relocaleDraft, unreadableAmount } from '@/lib/amount-bounds'
import { LoanScheduleCard } from '@/components/loan-schedule-card'
import {
  AreaChart,
  Area,
  Line,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
} from 'recharts'

// Rows per "Show more" on a non-credit-card account. Balances come from the
// server, so they hold whatever has been loaded (#1202).
const TRANSACTIONS_PAGE_SIZE = 100
// The API's cap on one page; a credit-card cycle is fetched in full.
const CYCLE_PAGE_SIZE = 500

function defaultFrom() {
  const now = new Date()
  return localDateString(new Date(now.getFullYear(), now.getMonth(), 1))
}

function defaultTo() {
  const now = new Date()
  return localDateString(new Date(now.getFullYear(), now.getMonth() + 1, 0))
}

function daysInMonth(year: number, month: number): number {
  return new Date(year, month + 1, 0).getDate()
}

/** Return the default cycle for a credit card: the cycle whose bill is *next due*.
 *
 * This is NOT the cycle containing today. When the statement has just closed
 * (e.g. gold: closes day 11, today is day 13, due day 16), the user wants to
 * see the bill they're about to pay (Abr 2026), not the brand-new open cycle
 * that's busy accumulating charges for next month's bill (Mai 2026). For accounts
 * where the close hasn't happened yet (e.g. TASSIO: close 28, today 13) the
 * "next due" cycle IS the open one, so this function returns the same as
 * creditCardCycleBoundaries(closeDay, today). */
function defaultCycleForCreditCard(
  closeDay: number | null | undefined,
  dueDay: number | null | undefined,
  reference: Date,
): { start: string; end: string } {
  if (!closeDay || !dueDay) {
    return creditCardCycleBoundaries(closeDay, reference)
  }
  // Step 1: find the next occurrence of dueDay on or after `reference`.
  const ref0 = new Date(reference)
  ref0.setHours(0, 0, 0, 0)
  const y = ref0.getFullYear()
  const m = ref0.getMonth()
  const clampDue = (yy: number, mm: number) => Math.min(dueDay, daysInMonth(yy, mm))
  const sameMonthDue = new Date(y, m, clampDue(y, m))
  let billDate: Date
  if (sameMonthDue.getTime() >= ref0.getTime()) {
    billDate = sameMonthDue
  } else {
    const ny = m === 11 ? y + 1 : y
    const nm = m === 11 ? 0 : m + 1
    billDate = new Date(ny, nm, clampDue(ny, nm))
  }
  // Step 2: find the cycle whose bill is `billDate` — its close date is the
  // most recent closeDay on or before billDate. The cycle's inclusive last
  // day is one day before that close (per Brazilian convention).
  const by = billDate.getFullYear()
  const bm = billDate.getMonth()
  const clampClose = (yy: number, mm: number) => Math.min(closeDay, daysInMonth(yy, mm))
  const sameMonthClose = new Date(by, bm, clampClose(by, bm))
  let cycleClose: Date
  if (sameMonthClose.getTime() <= billDate.getTime()) {
    cycleClose = sameMonthClose
  } else {
    const py = bm === 0 ? by - 1 : by
    const pm = bm === 0 ? 11 : bm - 1
    cycleClose = new Date(py, pm, clampClose(py, pm))
  }
  const refInsideCycle = new Date(cycleClose)
  refInsideCycle.setDate(refInsideCycle.getDate() - 1)
  return creditCardCycleBoundaries(closeDay, refInsideCycle)
}

/** The one cycle a closed bill the provider has not published belongs to.
 * A bank moves a due date around weekends, so look for the card's due day
 * from some days before the bill's. */
function cycleOfUnpublishedBill(
  closeDay: number | null | undefined,
  dueDay: number | null | undefined,
  bill: BillSettlement,
): { start: string; end: string } | null {
  if (!closeDay || !dueDay) return null
  const nearDue = addDays(parseISO(bill.due_date + 'T00:00:00'), -15)
  return defaultCycleForCreditCard(closeDay, dueDay, nearDue)
}

/** The window a credit card's page opens on, and the one "Clear filters" goes
 * back to: the cycle whose bill is due next (issue #2040).
 *
 * A published bill due today or later anchors it. Without one, cycle math
 * picks the bill due next, so on the close day, and until the provider
 * publishes the bill that just closed, the page shows that closed cycle and
 * its due date instead of the empty cycle that opened today. A cycle the
 * newest published bill already covers (its bank due date fell before the
 * card's due day) is never reopened: the page moves to the cycle after it.
 *
 * Before all that, a newest closed bill past its due date with nothing paying
 * it is the one to pay, so the page opens on it (issue #982). */
function defaultWindowForCreditCard(
  closeDay: number | null | undefined,
  dueDay: number | null | undefined,
  billsAsc: CreditCardBill[],
  currentBill: BillSettlement | null | undefined,
  reference: Date,
): { start: string; end: string } {
  const today = format(reference, 'yyyy-MM-dd')
  if (currentBill && currentBill.due_date < today && !isBillCovered(currentBill)) {
    const overdueIndex = billsAsc.findIndex(b => b.due_date === currentBill.due_date)
    if (overdueIndex >= 0) {
      return rangeForBill(billsAsc[overdueIndex], overdueIndex > 0 ? billsAsc[overdueIndex - 1] : null)
    }
    const cycle = cycleOfUnpublishedBill(closeDay, dueDay, currentBill)
    if (cycle) return cycle
  }
  const upcomingIndex = billsAsc.findIndex(b => b.due_date >= today)
  if (upcomingIndex >= 0) {
    return rangeForBill(billsAsc[upcomingIndex], upcomingIndex > 0 ? billsAsc[upcomingIndex - 1] : null)
  }
  const cycle = defaultCycleForCreditCard(closeDay, dueDay, reference)
  const newest = billsAsc.at(-1)
  if (newest && closeDay && cycle.start < closeDateForBill(newest.due_date, closeDay)) {
    return creditCardCycleBoundaries(closeDay, reference)
  }
  return cycle
}

/** Compute the bill due date for a credit card cycle whose end is `cycleEnd`.
 * Each bill is due on the next occurrence of `dueDay` strictly after the cycle's
 * statement close. Returns null when dueDay is not configured. */
function dueDateForCycle(cycleEnd: string, dueDay: number | null | undefined): string | null {
  if (!dueDay) return null
  const to = parseISO(cycleEnd + 'T00:00:00')
  const y = to.getFullYear()
  const m = to.getMonth()
  const clamp = (yy: number, mm: number) => Math.min(dueDay, daysInMonth(yy, mm))
  const sameMonth = new Date(y, m, clamp(y, m))
  let bill: Date
  if (sameMonth > to) {
    bill = sameMonth
  } else {
    const ny = m === 11 ? y + 1 : y
    const nm = m === 11 ? 0 : m + 1
    bill = new Date(ny, nm, clamp(ny, nm))
  }
  return format(bill, 'yyyy-MM-dd')
}

/** Build a "Maio 2026"-style label for a credit card cycle.
 * Brazilian convention: the bill is named after the month it's due, which is
 * the next occurrence of payment_due_day strictly after the cycle close. */
function creditCardCycleLabel(
  filterTo: string,
  dueDay: number | null | undefined,
  i18nLanguage: string,
): string {
  const dateFnsLocale = resolveDateFnsLocale(i18nLanguage)
  const to = parseISO(filterTo + 'T00:00:00')
  if (!dueDay) {
    return format(to, 'MMM yyyy', { locale: dateFnsLocale })
  }
  const y = to.getFullYear()
  const m = to.getMonth()
  const clamp = (yy: number, mm: number) => Math.min(dueDay, daysInMonth(yy, mm))
  const sameMonth = new Date(y, m, clamp(y, m))
  let bill: Date
  if (sameMonth > to) {
    bill = sameMonth
  } else {
    const ny = m === 11 ? y + 1 : y
    const nm = m === 11 ? 0 : m + 1
    bill = new Date(ny, nm, clamp(ny, nm))
  }
  return format(bill, 'MMM yyyy', { locale: dateFnsLocale })
}

/** One bar of the bill strip: a bill, a cycle with no bill yet, or a month
 * between two bills that the provider sent no bill for (`missingMonth`). */
type TimelineCycle = { start: string; end: string; bill?: CreditCardBill; missingMonth?: string }

/** A published statement is authoritative once closed (or already due when
 * its close is unknown). An open cycle still needs the sum of its rows. */
function closedPublishedBill(bill: CreditCardBill | null | undefined, today: string): CreditCardBill | null {
  return bill && (bill.settlement || bill.due_date <= today) ? bill : null
}

/** Build the [start, end] range a credit-card transaction would belong to
 * when the cycle is anchored on a real bill (issue #92). The bill's due_date
 * is the period end; the start is the day after the previous bill's due_date,
 * which is when the post-close cycle begins. For the oldest known bill we
 * fall back to a wide window so any older purchases still show up. */
function rangeForBill(
  bill: CreditCardBill,
  prevBill: CreditCardBill | null,
): { start: string; end: string } {
  const end = bill.due_date
  const start = prevBill
    ? format(addDays(parseISO(prevBill.due_date + 'T00:00:00'), 1), 'yyyy-MM-dd')
    : format(addDays(parseISO(bill.due_date + 'T00:00:00'), -45), 'yyyy-MM-dd')
  return { start, end }
}


/** Return the [start, end] dates of the billing cycle that CONTAINS `reference`.
 * Brazilian convention: a transaction ON the close day belongs to the NEXT
 * cycle, so the cycle boundaries are [previous close day, next close day − 1].
 * Falls back to "previous month → today" when no closeDay is configured. */
function creditCardCycleBoundaries(
  closeDay: number | null | undefined,
  reference: Date,
): { start: string; end: string } {
  if (!closeDay) {
    const y = reference.getFullYear()
    const m = reference.getMonth()
    return {
      start: format(new Date(y, m - 1, 1), 'yyyy-MM-dd'),
      end: format(reference, 'yyyy-MM-dd'),
    }
  }
  const ref0 = new Date(reference)
  ref0.setHours(0, 0, 0, 0)
  const y = ref0.getFullYear()
  const m = ref0.getMonth()
  const clamp = (yy: number, mm: number) => Math.min(closeDay, daysInMonth(yy, mm))
  // The cycle containing `reference` ends the day before the next close date
  // strictly after `reference`.
  const thisMonthClose = new Date(y, m, clamp(y, m))
  let nextClose: Date
  if (thisMonthClose.getTime() > ref0.getTime()) {
    nextClose = thisMonthClose
  } else {
    const nextY = m === 11 ? y + 1 : y
    const nextM = m === 11 ? 0 : m + 1
    nextClose = new Date(nextY, nextM, clamp(nextY, nextM))
  }
  const end = new Date(nextClose)
  end.setDate(end.getDate() - 1)
  // Start = the previous close day (the close day itself opens a new cycle).
  const prevY = nextClose.getMonth() === 0 ? nextClose.getFullYear() - 1 : nextClose.getFullYear()
  const prevM = nextClose.getMonth() === 0 ? 11 : nextClose.getMonth() - 1
  const start = new Date(prevY, prevM, clamp(prevY, prevM))
  return {
    start: format(start, 'yyyy-MM-dd'),
    end: format(end, 'yyyy-MM-dd'),
  }
}

function formatDateStr(dateStr: string, locale = 'pt-BR') {
  return new Date(dateStr + 'T00:00:00').toLocaleDateString(locale)
}

function formatFriendlyDate(dateStr: string, dateLocale: string) {
  // Compact friendly weekday+day+month — words follow the UI language, field
  // order follows the regional date setting (e.g. "Thu, Apr 16" vs "Thu, 16 Apr").
  return new Date(dateStr + 'T00:00:00').toLocaleDateString(dateLocale, {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
  })
}

/** Label a window that belongs to no bill and is not the open cycle, which is
 * what a hand-edited date range produces. Naming it after a bill month would
 * claim it is a statement it is not, so it says what it actually is. The year
 * only shows up when the range crosses one, to keep the header narrow. */
function cycleRangeLabel(from: string, to: string, i18nLanguage: string): string {
  const dfLocale = resolveDateFnsLocale(i18nLanguage)
  const pattern = from.slice(0, 4) === to.slice(0, 4) ? 'dd MMM' : "dd MMM ''yy"
  const at = (d: string) => format(parseISO(d + 'T00:00:00'), pattern, { locale: dfLocale })
  return `${at(from)} - ${at(to)}`
}

function utilizationColor(pct: number): string {
  if (pct >= 90) return 'bg-rose-500'
  if (pct >= 70) return 'bg-amber-400'
  if (pct >= 30) return 'bg-blue-500'
  return 'bg-emerald-500'
}

type TxWithBalance = Transaction & { runningBalance: number }

export default function AccountDetailPage() {
  const { id } = useParams<{ id: string }>()
  const { t, i18n } = useTranslation()
  const { mask, privacyMode, MASK } = usePrivacyMode()
  const { user } = useAuth()
  const { canWrite, hasModule } = useWorkspace()
  const goalsEnabled = hasModule?.('goals') ?? true
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const isMobile = useIsMobile()
  // Only the phone cards name groups.
  const { groupNameById } = useGroupNames(isMobile && hasModule('split_groups'))
  const queryClient = useQueryClient()
  const [dialogOpen, setDialogOpen] = useState(false)
  const editorReturnFocus = useRef<HTMLButtonElement | null>(null)
  const [editingTx, setEditingTx] = useState<Transaction | null>(null)
  const [transferDialogOpen, setTransferDialogOpen] = useState(false)
  const [adjustBalanceOpen, setAdjustBalanceOpen] = useState(false)
  const {
    mutation: createMutation,
    create: createTransaction,
    duplicateDraft,
    setDuplicateDraft,
    formResetKey,
    resetForm,
  } = useCreateTransaction({ onDone: () => setDialogOpen(false) })
  const openCreateDialog = () => {
    setEditingTx(null)
    resetForm(null)
    setDialogOpen(true)
  }
  const [filterFrom, setFilterFrom] = useState(defaultFrom)
  const [filterTo, setFilterTo] = useState(defaultTo)
  const [showPrimary, setShowPrimary] = useState(false)
  const [filterTouched, setFilterTouched] = useState(false)
  const handleFilterFromChange = (v: string) => { setFilterTouched(true); setFilterFrom(v) }
  const handleFilterToChange = (v: string) => { setFilterTouched(true); setFilterTo(v) }
  const { data: account, isLoading: accountLoading } = useQuery({
    queryKey: ['accounts', id],
    queryFn: () => accounts.get(id!),
    enabled: !!id,
  })
  const isCreditCard = account?.type === 'credit_card'
  // A bank that held part of the data back (issue #2481) explains an empty
  // or short list; the same query the accounts page uses.
  const { data: connectionsList } = useQuery({
    queryKey: ['connections'],
    queryFn: () => connections.list(),
    enabled: !!account?.connection_id,
  })
  const partialSync =
    connectionsList?.find((c) => c.id === account?.connection_id)?.last_sync_failure?.code === 'partial_sync'

  // Bills (faturas) from the provider's bills feed — issue #92. Only fetched
  // for CC accounts; non-CC and CC-without-bills both return [] so the UI
  // falls back to local cycle math wherever bills aren't available.
  // Declared before the initial cycle selection and navigation helpers.
  const { data: bills } = useQuery({
    queryKey: ['accounts', id, 'bills'],
    queryFn: () => accounts.bills(id!, 24),
    enabled: !!id && account?.type === 'credit_card',
  })
  const linkedCardsQuery = useQuery({
    queryKey: ['accounts', id, 'linked-cards'],
    queryFn: () => accounts.linkedCards(id!),
    enabled: !!id && account?.type === 'credit_card',
  })
  // Bills sorted oldest → newest, for indexing helpers below.
  const billsAsc = useMemo(() => {
    if (!bills) return []
    return [...bills].sort((a, b) => a.due_date.localeCompare(b.due_date))
  }, [bills])
  // The bill, if any, the active filter currently corresponds to. We always
  // set filterTo = bill.due_date when navigating to a bill, so the lookup is
  // a simple equality check.
  const activeBill = useMemo(() => {
    if (!billsAsc.length) return null
    return billsAsc.find(b => b.due_date === filterTo) ?? null
  }, [billsAsc, filterTo])
  // True when the user is on the trailing in-progress cycle. Backend uses this
  // to exclude already-billed txs from the cycle window so they don't double-
  // count against the in-progress bar/total.
  //
  // Not matching a bill is necessary but nowhere near sufficient: any window
  // the user picks by hand misses the equality check above, and asking for
  // unbilled transactions over a period that already closed drops the charges
  // those bills carry. Widening a cycle by five days used to shrink its total,
  // which is the one thing a wider window must never do. So the window also
  // has to start inside the cycle that is still open, which is what the
  // next-cycle arrow produces and a hand-edited range over history does not.
  const isInProgressCycle = useMemo(() => {
    if (activeBill || !billsAsc.length) return false
    const newestBill = billsAsc[billsAsc.length - 1]
    return isOpenCycleWindow(filterFrom, newestBill.due_date, account?.statement_close_day)
  }, [activeBill, billsAsc, filterFrom, account?.statement_close_day])

  // A window this page computed, as opposed to one the user picked in the
  // date fields. Every cycle range here comes out of creditCardCycleBoundaries
  // (the arrows, the timeline bars and the initial default all route through
  // it), so asking it for the cycle containing this window's end hands the
  // window back when it is one of them. A card with no close day has no cycles
  // to compare against, so it keeps the label it has always had.
  const isCycleMathWindow = useMemo(() => {
    const closeDay = account?.statement_close_day
    if (!closeDay) return true
    if (!filterFrom || !filterTo) return false
    const cycle = creditCardCycleBoundaries(closeDay, parseISO(filterTo + 'T00:00:00'))
    return cycle.start === filterFrom && cycle.end === filterTo
  }, [account?.statement_close_day, filterFrom, filterTo])

  const [cycleSource, setCycleSource] = useState<{ account: typeof account; bills: typeof bills } | null>(null)
  if (!cycleSource || cycleSource.account !== account || cycleSource.bills !== bills) {
    setCycleSource({ account, bills })
    if (account?.type === 'credit_card' && !filterTouched) {
      const range = defaultWindowForCreditCard(
        account.statement_close_day, account.payment_due_day, billsAsc, account.current_bill, new Date(),
      )
      setFilterFrom(range.start)
      setFilterTo(range.end)
    }
  }

  const shiftCycleBy = (direction: -1 | 1) => {
    setFilterTouched(true)
    // Bill-aware nav: step through the bills list when we have it, so prev/next
    // mirrors the bank's actual statements (handles dynamic close days).
    if (billsAsc.length > 0) {
      const currentIdx = activeBill
        ? billsAsc.indexOf(activeBill)
        : billsAsc.length // viewing in-progress cycle past the newest bill
      const newIdx = currentIdx + direction
      if (newIdx >= 0 && newIdx < billsAsc.length) {
        const next = billsAsc[newIdx]
        const prev = newIdx > 0 ? billsAsc[newIdx - 1] : null
        const { start, end } = rangeForBill(next, prev)
        setFilterFrom(start)
        setFilterTo(end)
        return
      }
      // Stepping forward past the newest bill = the in-progress cycle.
      // Use the full cycle-math range [prev_close, next_close-1] so a tx
      // dated on the previous close (Brazilian convention: belongs to the
      // NEXT cycle) shows up. The backend filters bill_id IS NULL in this
      // path so already-billed txs don't double-count against the bar.
      if (newIdx === billsAsc.length && account?.statement_close_day) {
        const cm = creditCardCycleBoundaries(account.statement_close_day, new Date())
        setFilterFrom(cm.start)
        setFilterTo(cm.end)
        return
      }
    }
    if (account?.type === 'credit_card' && account?.statement_close_day) {
      const ref = direction === -1
        ? new Date(parseISO(filterFrom + 'T00:00:00').getTime() - 86400000)
        : new Date(parseISO(filterTo + 'T00:00:00').getTime() + 86400000)
      const { start, end } = creditCardCycleBoundaries(account.statement_close_day, ref)
      setFilterFrom(start)
      setFilterTo(end)
      return
    }
    setFilterFrom(format(addMonths(parseISO(filterFrom + 'T00:00:00'), direction), 'yyyy-MM-dd'))
    setFilterTo(format(addMonths(parseISO(filterTo + 'T00:00:00'), direction), 'yyyy-MM-dd'))
  }

  const { data: accountsList } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accounts.list(),
  })
  const { data: pocketGoals } = useQuery({
    queryKey: ['goals', 'account-detail', id],
    queryFn: () => goalsApi.list(),
    enabled: !!id && goalsEnabled,
  })

  const { data: summary, isLoading: summaryLoading } = useQuery({
    // When a real bill anchors the active cycle, send bill_id AND the cycle
    // window. Backend ORs them so both bill_id-linked txs (bank truth) and
    // unlinked txs in the window (manual recurring, CSV imports) count.
    // For the in-progress cycle (no bill match), unbilled_only excludes
    // txs already linked to a closed bill (anti-double-count).
    queryKey: activeBill
      ? ['accounts', id, 'summary', { bill_id: activeBill.id, from: filterFrom, to: filterTo }]
      : ['accounts', id, 'summary', filterFrom, filterTo, { unbilled_only: isInProgressCycle }],
    queryFn: () => accounts.summary(
      id!,
      filterFrom || undefined,
      filterTo || undefined,
      activeBill?.id,
      isInProgressCycle || undefined,
    ),
    enabled: !!id,
  })

  // Previous cycle (for the Total da fatura comparison subtitle).
  // Only fires for credit cards with a statement_close_day set.
  const previousCycle = useMemo(() => {
    if (!account || account.type !== 'credit_card' || !account.statement_close_day) return null
    const dayBeforeStart = new Date(parseISO(filterFrom + 'T00:00:00').getTime() - 86400000)
    return creditCardCycleBoundaries(account.statement_close_day, dayBeforeStart)
  }, [account, filterFrom])

  const { data: previousCycleSummary } = useQuery({
    queryKey: ['accounts', id, 'summary', previousCycle?.start, previousCycle?.end],
    queryFn: () => accounts.summary(id!, previousCycle!.start, previousCycle!.end),
    enabled: !!id && !!previousCycle,
  })

  // Last 6 cycles (oldest → newest) for the bill timeline strip.
  // When we have a bills feed (Pluggy Regulado, etc.) the strip is driven
  // directly by bills — total comes from bill.total_amount, label from the
  // bill's actual due_date — so the bars match the bank statement-for-statement
  // even when the close day shifts month to month (issue #92). Otherwise we
  // fall back to local cycle math.
  const timelineCycles: TimelineCycle[] = useMemo(() => {
    if (!account || account.type !== 'credit_card') return []

    if (billsAsc.length > 0) {
      const cycles: TimelineCycle[] = []
      for (let i = 0; i < billsAsc.length; i++) {
        const b = billsAsc[i]
        const prev = i > 0 ? billsAsc[i - 1] : null
        // A month the provider sent no bill for keeps its place in the strip
        // as a "no bill" bar, so the months read in order (#2041).
        if (prev) {
          for (const month of monthsWithoutBill(prev.due_date, b.due_date)) {
            cycles.push({ start: month, end: month, missingMonth: month })
          }
        }
        cycles.push({ ...rangeForBill(b, prev), bill: b })
      }
      // The current in-progress cycle (no bill yet) is ALWAYS a trailing
      // bar when the account has any bills — charges accrue to the next
      // bill the moment the previous one closes, regardless of whether
      // its due date has passed. Skipping it hides the user's currently-
      // accumulating spend from the strip until ~10 days into the cycle.
      // Use the cycle-math range [prev_close, next_close-1] so a tx dated
      // on the previous close (which belongs to the NEXT cycle per
      // Brazilian convention) shows up. The backend's `bill_id IS NULL`
      // filter prevents already-billed txs from leaking in.
      // A cycle that has closed but whose bill isn't published yet gets its
      // own bar too, or the strip skips a month between the newest bill and
      // the open cycle.
      if (account.statement_close_day) {
        const closeDay = account.statement_close_day
        cycles.push(...cyclesAfterNewestBill(
          closeDateForBill(billsAsc[billsAsc.length - 1].due_date, closeDay),
          new Date(),
          ref => creditCardCycleBoundaries(closeDay, ref),
        ))
      }
      return cycles.slice(isMobile ? -4 : -6)
    }

    if (!account.statement_close_day) return []
    const cycles: { start: string; end: string }[] = []
    let ref = new Date()
    for (let i = 0; i < (isMobile ? 4 : 6); i++) {
      const c = creditCardCycleBoundaries(account.statement_close_day, ref)
      cycles.unshift(c)
      ref = new Date(parseISO(c.start + 'T00:00:00').getTime() - 86400000)
    }
    return cycles
  }, [account, billsAsc, isMobile])

  const timelineQueries = useQueries({
    queries: timelineCycles.map(c => ({
      // Bill-anchored cycles send bill_id AND the cycle window so the
      // backend includes both Pluggy-linked txs and any unlinked txs
      // (manual / recurring) the user placed in this cycle. The trailing
      // in-progress cycle (no bill) sets unbilled_only so prior-bill txs
      // that fall in the window aren't double-counted in the bar.
      queryKey: c.bill
        ? ['accounts', id, 'summary', { bill_id: c.bill.id, from: c.start, to: c.end }]
        : ['accounts', id, 'summary', c.start, c.end, { unbilled_only: billsAsc.length > 0 }],
      queryFn: () => accounts.summary(
        id!, c.start, c.end, c.bill?.id,
        c.bill ? undefined : (billsAsc.length > 0 || undefined),
      ),
      enabled: !!id && !c.missingMonth,
    })),
  })

  // A credit-card cycle is bounded by its bill, so the card needs every row
  // of the cycle rather than the first page (#1202). Each row carries the
  // balance right after it, seeded with the debt carried into the window
  // (#920), so the newest row lands on the account's balance.
  const { data: cycleTxData, isLoading: cycleTxLoading } = useQuery({
    queryKey: ['transactions', {
      account_id: id,
      bill_id: activeBill?.id,
      from: filterFrom,
      to: filterTo,
      include_opening_balance: true,
      include_running_balance: true,
      unbilled_only: isInProgressCycle,
      statement_view: isCreditCard,
    }],
    queryFn: async () => {
      const params = {
        account_id: id,
        // When the active cycle is a real bill, prefer bill_id (Pluggy's
        // truth: picks up charges the bank rolled outside the nominal date
        // range) AND keep from/to so manual / non-bill-linked txs (recurring
        // fills, CSV imports) bucketed into this cycle still show up.
        bill_id: activeBill?.id,
        // For the in-progress cycle (CC has bills, but no bill matches the
        // current view), exclude already-billed txs so the bar/list only
        // shows what's accumulating toward the next bill.
        unbilled_only: isInProgressCycle || undefined,
        // Credit-card cycle windows represent statements, so they are always
        // filtered by purchase date even when reporting uses accrual dates.
        statement_view: isCreditCard || undefined,
        from: filterFrom || undefined,
        to: filterTo || undefined,
        limit: CYCLE_PAGE_SIZE,
        include_opening_balance: true,
        include_running_balance: true,
      }
      const first = await transactions.list({ ...params, page: 1 })
      const items = [...first.items]
      // An empty page ends the loop even if `total` moved under us.
      for (let page = 2; items.length < first.total; page++) {
        const next = await transactions.list({ ...params, page })
        if (next.items.length === 0) break
        items.push(...next.items)
      }
      return { ...first, items }
    },
    enabled: !!id && account?.type === 'credit_card',
  })

  // Any other account pages through the period newest first. Each row
  // carries the balance right after it, which the server walks over the
  // whole range, so a page's balances don't depend on the pages before or
  // after it being loaded (#1202).
  const ledger = useInfiniteQuery({
    queryKey: ['transactions', { account_id: id, from: filterFrom, to: filterTo, limit: TRANSACTIONS_PAGE_SIZE, include_opening_balance: true, include_running_balance: true }],
    queryFn: ({ pageParam }) => transactions.list({
      account_id: id,
      from: filterFrom || undefined,
      to: filterTo || undefined,
      page: pageParam,
      limit: TRANSACTIONS_PAGE_SIZE,
      include_opening_balance: true,
      include_running_balance: true,
    }),
    initialPageParam: 1,
    getNextPageParam: (lastPage, pages) => {
      const loaded = pages.reduce((count, page) => count + page.items.length, 0)
      return loaded < lastPage.total && lastPage.items.length > 0 ? pages.length + 1 : undefined
    },
    enabled: !!id && !!account && account.type !== 'credit_card',
  })
  const ledgerItems = useMemo(
    () => ledger.data?.pages.flatMap((page) => page.items),
    [ledger.data],
  )
  const ledgerTotal = ledger.data?.pages.at(-1)?.total ?? 0

  // The chart spans the whole period whichever pages the list has loaded,
  // so its balances come from the server as well (#1202). A range longer than
  // the endpoint allows charts its latest part; the list still covers it all.
  const chartFrom = runningBalanceChartFrom(filterFrom, filterTo)
  const { data: runningBalanceSeries, isLoading: runningBalanceLoading } = useQuery({
    queryKey: ['accounts', id, 'running-balance', chartFrom, filterTo],
    queryFn: () => accounts.runningBalance(id!, chartFrom || undefined, filterTo || undefined),
    enabled: !!id && !!account && account.type !== 'credit_card',
  })

  // Non-materialized recurring projections are forecast rows. They are kept
  // separate from real transactions so pending and future commitments never
  // alter the current balance.
  const { data: projectedTxData } = useQuery({
    queryKey: ['dashboard', 'projected-transactions', { account_id: id, from: filterFrom, to: filterTo }],
    queryFn: () => dashboard.projectedTransactions({ account_id: id!, from: filterFrom, to: filterTo }),
    enabled: !!id && account?.type !== 'credit_card',
  })

  const { data: categoriesList } = useQuery({
    queryKey: ['categories'],
    queryFn: categoriesApi.list,
  })

  const { data: categoryGroupsList } = useQuery({
    queryKey: ['categoryGroups'],
    queryFn: categoryGroupsApi.list,
  })

  const updateMutation = useMutation({
    mutationFn: ({ id: txId, ...data }: TransactionSavePayload & { id: string }) =>
      transactions.update(txId, data),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('accounts.updated'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (payload: { id: string; applyTo?: TransactionApplyScope }) =>
      transactions.delete(payload.id, payload.applyTo ?? 'this'),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('transactions.deleted'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const unlinkTransferMutation = useMutation({
    mutationFn: (pairId: string) => transactions.unlinkTransfer(pairId),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('transactions.unlinkTransferSuccess'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  const reopenMutation = useMutation({
    mutationFn: () => accounts.reopen(id!),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      toast.success(t('accounts.accountReopened'))
    },
    onError: (err) => {
      if (isConnectionBusy(err)) {
        toast.warning(t('accounts.connectionBusy'))
      } else {
        toast.error(t('common.error'))
      }
    },
  })

  const [ccSettingsOpen, setCcSettingsOpen] = useState(false)
  const ccSettingsMutation = useMutation({
    mutationFn: async ({
      settings,
      cards,
    }: {
      settings: { credit_limit?: number | null; statement_close_day?: number | null; payment_due_day?: number | null }
      cards: { id: string; label: string }[]
    }) => {
      await accounts.update(id!, settings)
      if (cards.length === 0) return
      // Settings are already saved even if the label call below fails.
      await queryClient.invalidateQueries({ queryKey: ['accounts'] })
      await accounts.updateLinkedCards(id!, cards)
    },
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      queryClient.invalidateQueries({ queryKey: ['accounts', id, 'linked-cards'] })
      queryClient.invalidateQueries({ queryKey: ['accounts', 'linked-cards'] })
      setCcSettingsOpen(false)
      toast.success(t('accounts.updated'))
    },
    onError: (error) => toast.error(extractApiError(error)),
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
      from_goal_allocations?: GoalAllocationInput[]
      to_goal_allocations?: GoalAllocationInput[]
    }) => transactions.createTransfer(data),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setTransferDialogOpen(false)
      toast.success(t('transactions.transferCreated'))
    },
    onError: (error) => {
      toast.error(extractApiError(error))
    },
  })

  // Whether to use primary currency amounts (for foreign-currency accounts with toggle, or domestic accounts with foreign txs)
  const isForeignCurrency = account ? account.currency !== userCurrency : false
  // No real FX rate: the summary leaves the *_primary fields unset, so stay on
  // the account's own currency instead of labelling native amounts as converted.
  const fxFallback = summary?.fx_fallback === true
  const primaryShown = showPrimary && !fxFallback
  const usePrimary = !isForeignCurrency || primaryShown
  const displayCurrency = (isForeignCurrency && !primaryShown) ? (account?.currency || userCurrency) : userCurrency
  const txLoading = isCreditCard ? cycleTxLoading : ledger.isLoading
  const chartLoading = isCreditCard ? cycleTxLoading : runningBalanceLoading

  // Pseudo-transaction rows for non-materialized recurring projections.
  // Virtual: rendered with a "Previsão" badge, non-clickable, and merged
  // into displayRows where running balances are computed for them. The
  // projections endpoint already drops materialized occurrences; checking
  // the loaded rows as well covers a list fresher than the projections.
  const projectedRows = useMemo((): Transaction[] => {
    if (!projectedTxData) return []
    const unmaterialized = excludeMaterializedProjections(
      projectedTxData,
      ledgerItems ?? [],
    )
    return unmaterialized.map((p: ProjectedTransaction): Transaction => ({
      id: `projected-${p.recurring_id}-${p.date}`,
      user_id: '',
      account_id: id ?? null,
      category_id: p.category_id,
      category: p.category_name || p.category_icon || p.category_color
        ? {
            id: p.category_id ?? '',
            user_id: '',
            group_id: null,
            name: p.category_name ?? '',
            icon: p.category_icon ?? '',
            color: p.category_color ?? '',
            is_system: false,
            is_hidden: false,
            treat_as_transfer: p.category_treat_as_transfer,
            is_ignored: false,
          }
        : null,
      external_id: null,
      description: p.description,
      original_description: null,
      amount: p.amount,
      currency: p.currency,
      date: p.date,
      type: p.type,
      source: 'projected',
      status: 'posted',
      payee: null,
      payee_id: null,
      payee_name: null,
      notes: null,
      transfer_pair_id: null,
      amount_primary: p.amount_primary,
      fx_rate_used: null,
      fx_fallback: false,
      installment_series_id: null,
      installment_number: null,
      total_installments: null,
      installment_total_amount: null,
      installment_purchase_date: null,
      bill_id: null,
      card_masked_number: null,
      effective_bill_date: null,
      reporting_date_override: null,
      recurring_transaction_id: p.recurring_id,
      splits: [],
      is_ignored: false,
      virtual: true,
      ...projectedSplitSource(p),
    }))
  }, [projectedTxData, ledgerItems, id])

  // Balance at the start of the period, which projections dated before the
  // first real row of the range start from. For CC accounts this is not used
  // (cycle total starts from 0).
  const openingBalance = usePrimary
    ? (summary?.opening_balance_primary ?? summary?.opening_balance ?? 0)
    : (summary?.opening_balance ?? 0)

  const ignoredCategoryIds = useMemo(
    () => new Set((categoriesList ?? []).filter((c) => c.is_ignored).map((c) => c.id)),
    [categoriesList],
  )

  // Chart data:
  // - Non-CC: the server's end-of-day balance (pending rows included), with
  //   recurring projections added on top as a running forecast.
  // - CC: cumulative charges within the current cycle, starting at 0
  //   (answers "how much have I spent this cycle", ignores bill payments/transfers and ignored rows)
  const chartData = useMemo(() => {
    if (isCreditCard) {
      if (!cycleTxData?.items) return []
      const byDay = new Map<string, number>()
      for (const tx of cycleTxData.items) {
        if (tx.type !== 'debit') continue
        if (tx.source === 'opening_balance') continue
        if (tx.transfer_pair_id) continue
        if (
          tx.is_ignored
          || tx.category?.is_ignored
          || (tx.category_id != null && ignoredCategoryIds.has(tx.category_id))
        ) continue
        const amt = transactionAmountForBalance(tx, usePrimary, displayCurrency)
        if (amt == null) continue
        byDay.set(tx.date, (byDay.get(tx.date) ?? 0) + amt)
      }
      // Chart span: when a real bill is active, derive the range from the
      // actual debit dates so charges Pluggy bucketed outside our nominal
      // [prev_due+1, this_due] window (e.g. a 03/02 charge rolled into the
      // March bill) still show up. Otherwise use the cycle-math range.
      let rangeStart: string | null = null
      let rangeEnd: string | null = null
      if (activeBill) {
        const dates = Array.from(byDay.keys()).sort()
        if (dates.length === 0) return []
        rangeStart = dates[0]
        rangeEnd = activeBill.due_date < dates[dates.length - 1] ? dates[dates.length - 1] : activeBill.due_date
      } else if (filterFrom && filterTo) {
        rangeStart = filterFrom
        rangeEnd = filterTo
      }
      if (!rangeStart || !rangeEnd) return []
      const series: { label: string; date: string; balance: number }[] = []
      // Synthetic zero baseline (day before cycle start) so the line always
      // anchors at 0 even when the cycle's first day already has charges.
      const startDate = parseISO(rangeStart + 'T00:00:00')
      const baseline = new Date(startDate.getTime() - 86400000)
      const baselineKey = format(baseline, 'yyyy-MM-dd')
      series.push({ label: formatDateStr(baselineKey, dateLocale), date: baselineKey, balance: 0 })
      const cur = new Date(startDate)
      const end = new Date(rangeEnd + 'T00:00:00')
      let running = 0
      while (cur <= end) {
        const key = format(cur, 'yyyy-MM-dd')
        running += byDay.get(key) ?? 0
        series.push({ label: formatDateStr(key, dateLocale), date: key, balance: running })
        cur.setDate(cur.getDate() + 1)
      }
      return series
    }
    if (!runningBalanceSeries) return []
    const projectedByDay = new Map<string, number>()
    for (const tx of projectedRows) {
      const previous = projectedByDay.get(tx.date) ?? 0
      projectedByDay.set(tx.date, applyTransactionToBalance(previous, tx, usePrimary, displayCurrency))
    }
    let projected = 0
    return runningBalanceSeries.map((point) => {
      projected += projectedByDay.get(point.date) ?? 0
      const balance = usePrimary ? (point.balance_primary ?? point.balance) : point.balance
      return { label: formatDateStr(point.date, dateLocale), date: point.date, balance: balance + projected }
    })
  }, [isCreditCard, cycleTxData, ignoredCategoryIds, runningBalanceSeries, projectedRows, filterFrom, filterTo, dateLocale, usePrimary, displayCurrency, activeBill])

  // The card's statement rows carry the balance right after each of them from
  // the server, seeded with the debt carried into the window, so the newest
  // row reconciles with the account balance instead of restarting at zero
  // (#920). No projections: a card's statement is what the bank posted.
  const ccRunningTotal = useMemo((): TxWithBalance[] => {
    if (!isCreditCard || !cycleTxData?.items) return []
    return mergeRunningBalances(cycleTxData.items, [], {
      openingBalance,
      hasMore: false,
      usePrimary,
      displayCurrency,
    })
  }, [cycleTxData, isCreditCard, usePrimary, displayCurrency, openingBalance])

  // Merged list: real transactions, pending rows, and virtual recurring
  // projections. The newest row is the forecast at the end of the range,
  // even before the older pages are loaded (#1202).
  const displayRows = useMemo((): TxWithBalance[] => {
    if (isCreditCard) return ccRunningTotal
    if (!ledgerItems || summary === undefined) return []
    return mergeRunningBalances(ledgerItems, projectedRows, {
      openingBalance,
      hasMore: ledger.hasNextPage,
      usePrimary,
      displayCurrency,
    })
  }, [ledgerItems, ledger.hasNextPage, projectedRows, isCreditCard, summary, usePrimary, displayCurrency, openingBalance, ccRunningTotal])

  const totalBalance = (usePrimary ? summary?.current_balance_primary : undefined) ?? summary?.current_balance ?? 0
  const accountPocketGoals = goalsEnabled
    ? (pocketGoals ?? []).filter(
        goal => goal.tracking_type === 'pocket' && goal.account_id === id,
      )
    : []
  const pocketReserved = sumPocketAmounts(accountPocketGoals.map(goal => goal.current_amount))
  const pocketFree = pocketAvailable(summary?.current_balance ?? 0, pocketReserved)
  const projectedBalance = isCreditCard
    ? (displayRows[0]?.runningBalance ?? openingBalance)
    : (chartData.at(-1)?.balance ?? openingBalance)

  const actualIncome = (usePrimary ? summary?.monthly_income_primary : undefined) ?? summary?.monthly_income ?? 0
  const actualExpenses = (usePrimary ? summary?.monthly_expenses_primary : undefined) ?? summary?.monthly_expenses ?? 0
  const projectedIncome = (usePrimary ? summary?.projected_income_primary : undefined) ?? summary?.projected_income ?? actualIncome
  const projectedExpenses = (usePrimary ? summary?.projected_expenses_primary : undefined) ?? summary?.projected_expenses ?? actualExpenses
  const hasProjectedIncome = Math.abs(projectedIncome - actualIncome) > 0.005
  const hasProjectedExpenses = Math.abs(projectedExpenses - actualExpenses) > 0.005

  const resolvedDefaultRange = account?.type === 'credit_card'
    ? defaultWindowForCreditCard(account.statement_close_day, account.payment_due_day, billsAsc, account.current_bill, new Date())
    : { start: defaultFrom(), end: defaultTo() }
  const hasFilters = filterFrom !== resolvedDefaultRange.start || filterTo !== resolvedDefaultRange.end

  // The mobile transaction view is intentionally grouped by day so the date
  // remains visible without spending a full column on every row.
  const groupedByDate = useMemo(() => {
    // A day is the date the server orders by. Projections are placed among the
    // rows by bank date, so a day's rows are not always next to each other.
    const days = new Map<string, TxWithBalance[]>()
    for (const tx of displayRows) {
      const date = listDate(tx)
      const items = days.get(date)
      if (items) items.push(tx)
      else days.set(date, [tx])
    }
    return Array.from(days, ([date, items]) => ({ date, items }))
      .sort((a, b) => b.date.localeCompare(a.date))
  }, [displayRows])

  const dayBlocks = isMobile && !txLoading && displayRows.length > 0

  const isLoading = accountLoading || summaryLoading

  if (isLoading) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32" />
        <Skeleton className="h-64" />
      </div>
    )
  }

  if (!account) {
    return <p className="text-muted-foreground">{t('accounts.notFound')}</p>
  }

  return (
    <div>
      {/* Header */}
      <div className="mb-6 space-y-4">
        {/* Breadcrumb */}
        <Link
          to="/accounts"
          className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground"
        >
          <ArrowLeft aria-hidden="true" className="size-3.5 rtl:rotate-180" />
          {t('accounts.backToAccounts')}
        </Link>

        {/* Title row */}
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <h1 className="break-words text-2xl font-semibold tracking-tight text-foreground sm:text-3xl">
              {getAccountName(account)}
            </h1>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-muted-foreground">
                {t(`accounts.type${account.type.split('_').map(s => s[0].toUpperCase() + s.slice(1)).join('')}`, account.type)}
              </span>
              {(account.connection_links?.filter((l) => l.status === 'active').length ?? 0) > 1 && (
                <Badge variant="secondary" className="text-[10px] px-1.5 py-0 h-4 inline-flex items-center gap-1">
                  <Users className="h-2.5 w-2.5" />
                  {t('accounts.jointAccount')}
                </Badge>
              )}
              {isCreditCard && (() => {
                const notice = billNotice(t, account.current_bill, account.next_due_date)
                if (!notice || (notice.days != null && notice.days > 7)) return null
                const tone =
                  notice.days == null ? 'bg-emerald-100 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-400'
                  : notice.days <= 3 ? 'bg-rose-100 dark:bg-rose-500/20 text-rose-700 dark:text-rose-400'
                  : 'bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400'
                return (
                  <>
                    <span className="text-muted-foreground text-xs">·</span>
                    <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-bold ${tone}`}>
                      {notice.text}
                    </span>
                  </>
                )
              })()}
              {isCreditCard && canWrite && (!account.statement_close_day || !account.payment_due_day) && (
                <>
                  <span className="text-muted-foreground text-xs">·</span>
                  <button
                    type="button"
                    onClick={() => setCcSettingsOpen(true)}
                    title={t('accounts.cycleMissingHint')}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400 hover:bg-amber-200 dark:hover:bg-amber-500/30 transition-colors cursor-pointer"
                  >
                    <HelpCircle className="h-3 w-3" />
                    {t('accounts.cycleMissing')}
                  </button>
                </>
              )}
            </div>
          </div>
          {!account.is_closed && canWrite && (
            <div className="flex flex-wrap items-center gap-2 sm:shrink-0 sm:justify-end">
              {!account.connection_id && account.type !== 'loan' && (
                <Button variant="outline" size="sm" onClick={() => setAdjustBalanceOpen(true)}>
                  <Scale className="h-4 w-4 me-1" />
                  {t('accounts.adjustBalance')}
                </Button>
              )}
              <Button
                variant="outline"
                size="sm"
                onClick={() => setTransferDialogOpen(true)}
              >
                <ArrowLeftRight className="h-4 w-4 me-1" />
                {t('transactions.transfer')}
              </Button>
              <Button size="sm" onClick={openCreateDialog}>
                <Plus className="h-4 w-4 me-1" />
                <span className="sm:hidden">{t('common.add')}</span>
                <span className="hidden sm:inline">{t('transactions.addManual')}</span>
              </Button>
            </div>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:gap-3">
          {isCreditCard ? (
            <div className="flex items-center gap-1">
              <button
                type="button"
                className="grid size-11 shrink-0 place-items-center rounded-lg border border-border bg-card text-muted-foreground transition-colors hover:text-foreground sm:size-8"
                onClick={() => shiftCycleBy(-1)}
                title={t('accounts.previousCycle')}
              >
                <ChevronLeft aria-hidden="true" className="size-4 rtl:rotate-180" />
              </button>
              <Popover>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    className="inline-flex min-h-11 min-w-0 flex-1 cursor-pointer items-center justify-center rounded-lg border border-border bg-card px-3 py-1.5 text-center text-sm text-foreground capitalize transition-colors hover:bg-muted/50 sm:min-h-8 sm:min-w-[140px]"
                  >
                    {activeBill
                      ? format(parseISO(activeBill.due_date + 'T00:00:00'), 'MMM yyyy', {
                          locale: resolveDateFnsLocale(i18n.resolvedLanguage ?? i18n.language),
                        })
                      : isCycleMathWindow
                        ? creditCardCycleLabel(filterTo, account?.payment_due_day, i18n.language)
                        : cycleRangeLabel(filterFrom, filterTo, i18n.resolvedLanguage ?? i18n.language)}
                  </button>
                </PopoverTrigger>
                <PopoverContent align="center" className="w-auto p-3 space-y-3">
                  <div className="space-y-1.5">
                    <Label className="text-xs">{t('transactions.from')}</Label>
                    <DatePickerInput
                      value={filterFrom}
                      onChange={handleFilterFromChange}
                      placeholder={t('transactions.from')}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label className="text-xs">{t('transactions.to')}</Label>
                    <DatePickerInput
                      value={filterTo}
                      onChange={handleFilterToChange}
                      placeholder={t('transactions.to')}
                    />
                  </div>
                </PopoverContent>
              </Popover>
              <button
                type="button"
                className="grid size-11 shrink-0 place-items-center rounded-lg border border-border bg-card text-muted-foreground transition-colors hover:text-foreground sm:size-8"
                onClick={() => shiftCycleBy(1)}
                title={t('accounts.nextCycle')}
              >
                <ChevronRight aria-hidden="true" className="size-4 rtl:rotate-180" />
              </button>
            </div>
          ) : (
            <>
              <div className="flex items-center gap-2">
                <label className="text-sm text-muted-foreground hidden md:inline">{t('transactions.from')}</label>
                <DatePickerInput
                  value={filterFrom}
                  onChange={handleFilterFromChange}
                  placeholder={t('transactions.from')}
                />
              </div>
              <div className="flex items-center gap-2">
                <label className="text-sm text-muted-foreground hidden md:inline">{t('transactions.to')}</label>
                <DatePickerInput
                  value={filterTo}
                  onChange={handleFilterToChange}
                  placeholder={t('transactions.to')}
                />
              </div>
            </>
          )}
          {hasFilters && (
            <Button
              variant="ghost"
              size="sm"
              className="text-muted-foreground hover:text-foreground min-h-[44px] min-w-[44px] px-3 shrink-0"
              aria-label={t('transactions.clearFilters')}
              title={t('transactions.clearFilters')}
              onClick={() => {
                setFilterTouched(false)
                if (account?.type === 'credit_card') {
                  const { start, end } = resolvedDefaultRange
                  setFilterFrom(start)
                  setFilterTo(end)
                } else {
                  setFilterFrom(defaultFrom())
                  setFilterTo(defaultTo())
                }
              }}
            >
              <X className="h-3.5 w-3.5 sm:me-1" />
              <span className="hidden sm:inline">{t('transactions.clearFilters')}</span>
            </Button>
          )}
          {isForeignCurrency && (
            <div className="ms-auto inline-flex rounded-lg border border-border bg-muted p-0.5 text-xs font-medium">
              <button
                onClick={() => setShowPrimary(false)}
                className={`px-3 py-1.5 rounded-md transition-colors ${!primaryShown ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {account.currency}
              </button>
              <button
                onClick={() => setShowPrimary(true)}
                disabled={fxFallback}
                title={fxFallback ? t('transactions.fxFallbackBanner') : undefined}
                className={`px-3 py-1.5 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${primaryShown ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {userCurrency}
              </button>
            </div>
          )}
        </div>
      </div>

      {account.is_closed && (
        <div className="flex items-center justify-between rounded-lg border border-border bg-muted px-4 py-3 mb-6">
          <span className="text-sm text-muted-foreground">{t('accounts.closedBanner')}</span>
          {canWrite && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => reopenMutation.mutate()}
              disabled={reopenMutation.isPending}
            >
              {t('accounts.reopen')}
            </Button>
          )}
        </div>
      )}

      {/* Bill timeline (last 6 cycles) — only for CC with cycle metadata */}
      {isCreditCard && timelineCycles.length > 0 && (() => {
        const dfLocale = resolveDateFnsLocale(i18n.resolvedLanguage ?? i18n.language)
        const today = format(new Date(), 'yyyy-MM-dd')
        const totals = timelineQueries.map((q, i) => {
          const c = timelineCycles[i]
          // As in the bill headline (#2557), a closed statement includes
          // advance payments, discounts and other adjustments that the rows'
          // sum may not capture. Keep the cycle forecast for open statements.
          const published = closedPublishedBill(c.bill, today)
          const total = Number(published?.total_amount ?? q.data?.projected_expenses ?? q.data?.monthly_expenses ?? 0)
          return {
            ...c,
            total,
            currency: published?.currency ?? account.currency,
            loading: !published && q.isLoading,
          }
        })
        const max = Math.max(1, ...totals.map(c => c.total))
        // Different currencies have no common scale without an FX rate for
        // the published totals. Keep the labels but don't compare heights.
        const comparable = new Set(totals.filter(c => !c.missingMonth && !c.loading).map(c => c.currency.toUpperCase())).size <= 1
        return (
          <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 mb-6">
            <div className="flex items-end gap-2 sm:gap-3 overflow-x-auto pb-1">
              {totals.map((c, i) => {
                if (c.missingMonth) {
                  // Nothing to open: the provider sent no bill for this month.
                  return (
                    <div
                      key={i}
                      data-testid="bill-strip-missing-month"
                      className="flex-1 min-w-[60px] flex flex-col items-center gap-1.5 px-1 py-2"
                    >
                      <div className="h-12 w-full flex items-end justify-center">
                        <div className="w-6 rounded-sm bg-muted-foreground/20" style={{ height: '4%' }} />
                      </div>
                      <p className="text-[10px] sm:text-xs font-medium capitalize text-muted-foreground">
                        {format(parseISO(c.missingMonth + 'T00:00:00'), 'MMM yyyy', { locale: dfLocale })}
                      </p>
                      <p className="text-[10px] sm:text-xs text-muted-foreground">
                        {t('accounts.noBillForMonth')}
                      </p>
                    </div>
                  )
                }
                const isCurrent = c.start === filterFrom && c.end === filterTo
                const heightPct = c.total > 0 ? (comparable ? Math.max(8, (c.total / max) * 100) : 50) : 4
                // When a bill anchors this cycle, label by the bill's actual
                // month (handles dynamic close days). Otherwise fall back to
                // the cycle-math label that maps close → due → month.
                const label = c.bill
                  ? format(parseISO(c.bill.due_date + 'T00:00:00'), 'MMM yyyy', { locale: dfLocale })
                  : creditCardCycleLabel(c.end, account.payment_due_day, i18n.language)
                return (
                  <button
                    key={i}
                    type="button"
                    onClick={() => {
                      setFilterTouched(true)
                      setFilterFrom(c.start)
                      setFilterTo(c.end)
                    }}
                    className={`group flex-1 min-w-[60px] flex flex-col items-center gap-1.5 px-1 py-2 rounded-lg transition-colors ${isCurrent ? 'bg-rose-50 dark:bg-rose-500/10' : 'hover:bg-muted/50'}`}
                  >
                    <div className="h-12 w-full flex items-end justify-center">
                      {c.loading ? (
                        <div className="w-6 h-3 rounded-sm bg-muted animate-pulse" />
                      ) : (
                        <div
                          className={`w-6 rounded-sm transition-colors ${isCurrent ? 'bg-rose-500' : c.total > 0 ? 'bg-rose-300 dark:bg-rose-500/40 group-hover:bg-rose-400' : 'bg-muted-foreground/20'}`}
                          style={{ height: `${heightPct}%` }}
                        />
                      )}
                    </div>
                    <p className={`text-[10px] sm:text-xs font-medium capitalize ${isCurrent ? 'text-rose-700 dark:text-rose-400' : 'text-muted-foreground'}`}>
                      {label}
                    </p>
                    <p className={`text-[10px] sm:text-xs font-semibold tabular-nums ${isCurrent ? 'text-foreground' : 'text-muted-foreground'}`}>
                      {c.loading ? '—' : mask(formatCurrency(c.total, c.currency, locale))}
                    </p>
                  </button>
                )
              })}
            </div>
          </div>
        )
      })()}

      {/* Compact stat bar */}
      {isCreditCard ? (() => {
        // What the cycle's rows add up to: the summary endpoint nets refund
        // credits against debits for CC accounts.
        const cycleSpending = (primaryShown ? summary?.projected_expenses_primary : undefined) ?? summary?.projected_expenses ?? summary?.monthly_expenses ?? 0
        // Total da fatura. A closed bill the bank published is what is owed:
        // its total nets what was paid ahead and keeps the charges the bank put
        // on it, which the rows can't tell (#2557). The rows' sum stays beside
        // it. A bill still open for purchases, and a card without published
        // bills, show the rows' sum. A bill has a settlement once its close is
        // known and past; without a known close, one already due is closed too.
        const publishedBill = closedPublishedBill(activeBill, format(new Date(), 'yyyy-MM-dd'))
        // A card without bills from the bank takes off the credit earlier
        // cycles left on it, so the bill matches the card's balance (#2345).
        // Only a credit carries over: older debt is paid on its own bill.
        const carriedCredit = billsAsc.length === 0
          ? (primaryShown ? summary?.carried_credit_primary : undefined) ?? summary?.carried_credit ?? 0
          : 0
        const billTotal = publishedBill ? Number(publishedBill.total_amount) : cycleSpending - carriedCredit
        const billCurrency = publishedBill ? publishedBill.currency : displayCurrency
        // In another currency the two amounts can't be told apart by value.
        const showCycleSpending = publishedBill != null ? (
          billCurrency.toUpperCase() !== displayCurrency.toUpperCase()
          || Math.abs(cycleSpending - billTotal) > 0.005
        ) : carriedCredit > 0.005
        // "Default cycle" = the bill the user is here to pay (next due). The
        // AGORA tag on Limite disponível only shows when viewing a different cycle.
        const isDefaultCycle =
          filterFrom === resolvedDefaultRange.start && filterTo === resolvedDefaultRange.end
        // Compute the due date for THIS cycle. activeBill.due_date is the
        // bank-truth date and varies month-to-month with weekends/holidays.
        // What was paid of the bill on screen. A card with no published bills
        // only knows about its newest closed one, whose due date the bank may
        // have moved off the card's due day. Only its own cycle takes that
        // date; a published bill already has its window, and every other
        // cycle keeps the card's due day.
        const currentBill = account.current_bill
        const nominalDueDate = dueDateForCycle(filterTo, account.payment_due_day)
        const unpublishedCycle = currentBill && !billsAsc.some(b => b.due_date === currentBill.due_date)
          ? cycleOfUnpublishedBill(account.statement_close_day, account.payment_due_day, currentBill)
          : null
        const cycleDueDate = activeBill
          ? activeBill.due_date
          : currentBill && unpublishedCycle?.end === filterTo
            ? currentBill.due_date
            : nominalDueDate
        const isCurrentBill = currentBill != null && currentBill.due_date === cycleDueDate
        const settlement = activeBill?.settlement ?? (isCurrentBill ? currentBill : null)
        const notice = billNotice(t, settlement, cycleDueDate)
        // Show the countdown whenever the due date is upcoming (future or today),
        // OR when the bill to pay is overdue (urgent, needs paying). Hide for
        // past bills the user can't act on.
        const dueSubtitle = (() => {
          if (!notice) return null
          if (notice.days == null || notice.days >= 0) return notice.text
          if (isDefaultCycle || isCurrentBill) return t('accounts.overdueDays', { count: Math.abs(notice.days) })
          return null
        })()
        const dueSubtitleClass =
          notice?.covered ? 'text-emerald-600'
          : notice?.days != null && notice.days <= 3 ? 'text-rose-500'
          : notice?.days != null && notice.days <= 7 ? 'text-amber-600'
          : 'text-muted-foreground'
        const paidSubtitle = (() => {
          if (!settlement) return null
          const billMoney = (amount: number) => mask(formatCurrency(amount, settlement.currency, locale))
          if (settlement.status === 'partial') {
            return t('accounts.billPartlyPaid', {
              paid: billMoney(settlement.paid_amount),
              remaining: billMoney(settlement.remaining_amount),
            })
          }
          if (settlement.status === 'paid' && settlement.last_payment_date) {
            return t('accounts.billPaidOn', {
              amount: billMoney(settlement.paid_amount),
              date: formatDateStr(settlement.last_payment_date, dateLocale),
            })
          }
          return null
        })()
        // Cycle-over-cycle comparison: any time we have a previous cycle to
        // compare against. A current bill of 0 is still meaningful (shows -100%
        // and tells the user "nothing spent yet vs last month").
        // Cycle-over-cycle comparison. When we have a previous bill, use ITS
        // total_amount as the prev (stable bank snapshot — the date-range
        // summary endpoint can't bucket linked txs by bill_id and ends up
        // mismatched). Falls back to summary for the cycle-math case.
        let prevLabelBill: CreditCardBill | null = null
        if (activeBill) {
          const idx = billsAsc.indexOf(activeBill)
          prevLabelBill = idx > 0 ? billsAsc[idx - 1] : null
        } else if (billsAsc.length > 0) {
          const newest = billsAsc[billsAsc.length - 1]
          const today = format(new Date(), 'yyyy-MM-dd')
          if (newest.due_date < today) {
            prevLabelBill = newest
          }
        }
        // Without bills, the cycle before is also netted of the credit it
        // carried, so both sides of the comparison are the same measure.
        const previousCarriedCredit = billsAsc.length === 0
          ? previousCycleSummary?.carried_credit ?? 0
          : 0
        const prevTotal = prevLabelBill
          ? Number(prevLabelBill.total_amount)
          : (previousCycleSummary?.monthly_expenses ?? 0) - previousCarriedCredit
        // A published bill is compared with the bill before it, one measure
        // on both sides, and only in the same currency.
        const sameMeasure = !publishedBill || (
          prevLabelBill != null && prevLabelBill.currency.toUpperCase() === publishedBill.currency.toUpperCase()
        )
        const showComparison = (prevLabelBill || previousCycle) && prevTotal > 0 && sameMeasure
        const deltaPct = showComparison ? ((billTotal - prevTotal) / prevTotal) * 100 : null
        const prevCycleLabel = prevLabelBill
          ? format(parseISO(prevLabelBill.due_date + 'T00:00:00'), 'MMM yyyy', {
              locale: resolveDateFnsLocale(i18n.resolvedLanguage ?? i18n.language),
            })
          : previousCycle
            ? creditCardCycleLabel(previousCycle.end, account.payment_due_day, i18n.language)
            : null
        return (
          // Each figure stays on one line, so a card needs room for it: a
          // third of a phone is about 66 px of text, and a third of 640 px
          // still cut "R$ 8.765.432,10". Until the row itself is 56rem wide
          // (896 px: about 256 px of text a card) the bill takes the whole
          // row and the other two share the next one. The row's own width
          // decides, not the window's, so the sidebar is counted.
          <div className="@container mb-6">
          <div className="grid grid-cols-2 @4xl:grid-cols-3 gap-2 sm:gap-4" data-testid="card-summary-row">
            <div className="col-span-2 @4xl:col-span-1 bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
              <p className="mb-1 text-xs font-medium text-muted-foreground">
                {t('accounts.cycleBillTotal')}
              </p>
              <p className="text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums text-foreground whitespace-nowrap">
                {mask(formatCurrency(billTotal, billCurrency, locale))}
              </p>
              {deltaPct != null && prevCycleLabel && (
                <p className={`text-[10px] sm:text-xs font-medium mt-0.5 tabular-nums ${deltaPct > 0 ? 'text-rose-500' : 'text-emerald-600'}`}>
                  {/* The sign of the unrounded change: a 0.4% rise still reads "+0%". */}
                  {mask(`${deltaPct > 0 ? '+' : ''}${formatPercent(deltaPct, locale, { digits: 0 })}`)} <span className="text-muted-foreground font-normal">vs {prevCycleLabel}</span>
                </p>
              )}
              {showCycleSpending && (
                // Label and figure on lines of their own: in a third of a
                // phone's width a single line cut the figure off (#1145).
                <div className="text-[10px] sm:text-xs text-muted-foreground mt-0.5">
                  <p className="break-words">{t('accounts.cycleSpending')}</p>
                  <p className="tabular-nums whitespace-nowrap">{mask(formatCurrency(cycleSpending, displayCurrency, locale))}</p>
                </div>
              )}
            </div>
            <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
              <p className="text-xs font-medium text-muted-foreground mb-1 flex flex-wrap items-center gap-1">
                <span className="min-w-0 break-words">{t('accounts.availableCredit')}</span>
                <span className="inline-flex items-center px-1 py-0 rounded text-[8px] sm:text-[9px] font-bold uppercase tracking-wide bg-muted text-muted-foreground shrink-0">
                  {t('accounts.currentTag')}
                </span>
              </p>
              <p className="text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums text-emerald-600 whitespace-nowrap">
                {account.available_credit != null
                  ? mask(formatCurrency(Number(account.available_credit), account.currency, locale))
                  : '—'}
              </p>
            </div>
            <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
              <p className="mb-1 text-xs font-medium text-muted-foreground">
                {t('accounts.dueDate')}
              </p>
              <p className="text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums text-foreground">
                {cycleDueDate ? formatFriendlyDate(cycleDueDate, dateLocale) : '—'}
              </p>
              {dueSubtitle && (
                <p className={`text-[10px] sm:text-xs font-medium mt-0.5 ${dueSubtitleClass}`}>
                  {dueSubtitle}
                </p>
              )}
              {paidSubtitle && (
                <p className="text-[10px] sm:text-xs text-muted-foreground tabular-nums">{paidSubtitle}</p>
              )}
            </div>
          </div>
          </div>
        )
      })() : (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 sm:gap-4 mb-6">
          <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
            <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-1 truncate">
              {t('accounts.currentBalance')}
            </p>
            <p className={`text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums ${(summary?.current_balance ?? 0) < 0 ? 'text-rose-500' : 'text-emerald-600'}`}>
              {mask(formatCurrency(totalBalance, displayCurrency, locale))}
            </p>
            {accountPocketGoals.length > 0 && account && (
              <div className="mt-1 space-y-0.5 text-[10px] sm:text-xs text-muted-foreground">
                {/* The line wraps on a narrow card, and the amount moves down whole. */}
                <p>{t('goals.reserved')}: <span className="whitespace-nowrap tabular-nums">{mask(formatCurrency(pocketReserved, account.currency, locale))}</span></p>
                <p className={pocketFree < 0 ? 'text-rose-500' : undefined}>{t('goals.accountAvailable')}: <span className="whitespace-nowrap tabular-nums">{mask(formatCurrency(pocketFree, account.currency, locale))}</span></p>
              </div>
            )}
          </div>
          <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
            <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-1 truncate">
              {t('accounts.projectedBalance', 'Projected balance')}
            </p>
            <p className={`text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums ${projectedBalance < 0 ? 'text-rose-500' : 'text-emerald-600'}`}>
              {mask(formatCurrency(projectedBalance, displayCurrency, locale))}
            </p>
            {/* Naming the gap keeps the two cards from reading as a
                contradiction: the forecast is the current balance plus the
                money that has not settled yet. Same "label: value" shape as
                the projected income/expense sub-lines beside it. */}
            {Math.abs(projectedBalance - totalBalance) > 0.005 && (
              <p className="text-[10px] sm:text-xs text-muted-foreground truncate">
                {t('accounts.notSettled')}: {mask(formatCurrency(Math.abs(projectedBalance - totalBalance), displayCurrency, locale))}
              </p>
            )}
          </div>
          <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
            <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-1 truncate">
              {t('accounts.income')}
            </p>
            <p className="text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums text-emerald-600">
              {mask(formatCurrency(actualIncome, displayCurrency, locale))}
            </p>
            {hasProjectedIncome && (
              <p className="text-[10px] sm:text-xs text-muted-foreground truncate">
                {t('accounts.projectedIncome')}: {mask(formatCurrency(projectedIncome, displayCurrency, locale))}
              </p>
            )}
          </div>
          <div className="bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 overflow-hidden">
            <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-1 truncate">
              {t('accounts.expenses')}
            </p>
            <p className="text-[length:clamp(0.7rem,3.5vw,1.25rem)] sm:text-2xl font-bold tabular-nums text-rose-500">
              {mask(formatCurrency(actualExpenses, displayCurrency, locale))}
            </p>
            {hasProjectedExpenses && (
              <p className="text-[10px] sm:text-xs text-muted-foreground truncate">
                {t('accounts.projectedExpenses')}: {mask(formatCurrency(projectedExpenses, displayCurrency, locale))}
              </p>
            )}
          </div>
        </div>
      )}

      {!isCreditCard && (account.reserved_balances?.length ?? 0) > 0 && (
        <div className="bg-card rounded-xl border border-border shadow-sm p-4 sm:p-5 mb-6">
          <p className="text-sm font-semibold text-foreground mb-1">
            {t('accounts.reservedBalances')}
          </p>
          <p className="text-[10px] sm:text-xs text-muted-foreground mb-3">
            {t('accounts.reservedBalancesHint')}
          </p>
          <ul className="space-y-2">
            {account.reserved_balances!.map((reserved) => (
              <li
                key={reserved.id}
                className="flex items-center justify-between gap-3 text-sm"
              >
                <span className="text-muted-foreground truncate">
                  {reserved.name || t('accounts.reservedBalanceFallback')}
                </span>
                <span className="tabular-nums text-foreground shrink-0">
                  {mask(formatCurrency(Number(reserved.amount), reserved.currency, locale))}
                </span>
              </li>
            ))}
          </ul>
          <div className="flex items-center justify-between gap-3 mt-3 pt-3 border-t border-border text-sm">
            <span className="font-medium text-muted-foreground">
              {t('accounts.reservedTotal')}
            </span>
            <span className="font-bold tabular-nums text-foreground">
              {mask(formatCurrency(Number(account.reserved_total ?? 0), account.currency, locale))}
            </span>
          </div>
        </div>
      )}

      {isCreditCard && (() => {
        const limit = account.credit_limit != null ? Number(account.credit_limit) : null
        // The limit is taken by everything still owed on the card, across
        // cycles (open bill, unpaid bills, future installments), not only by
        // the cycle being viewed. The API already works that out as
        // available_credit, in the card's currency, so the bar is the same
        // whichever cycle is selected.
        const utilized = limit != null && account.available_credit != null
          ? limit - Number(account.available_credit)
          : null
        const rawPct = limit != null && limit > 0 && utilized != null ? (utilized / limit) * 100 : null
        const pct = rawPct != null ? Math.min(100, rawPct) : null
        return (
          <div className="bg-card rounded-xl border border-border shadow-sm p-4 sm:p-5 mb-6">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-2">
                {account.card_brand && (
                  <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-foreground/5 text-foreground text-[10px] sm:text-xs font-bold tracking-wide uppercase">
                    {account.card_brand}
                  </span>
                )}
                {account.card_level && (
                  <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400 text-[10px] sm:text-xs font-bold tracking-wide uppercase">
                    {account.card_level}
                  </span>
                )}
                {!account.card_brand && !account.card_level && (
                  <p className="text-[10px] sm:text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    {t('accounts.typeCreditCard')}
                  </p>
                )}
              </div>
              {canWrite && (
                <button
                  type="button"
                  onClick={() => setCcSettingsOpen(true)}
                  className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                  title={t('common.edit')}
                >
                  <Pencil size={13} />
                </button>
              )}
            </div>
            {limit != null && pct != null && rawPct != null && (
              <>
                <div className="flex items-baseline justify-between mb-2">
                  <p className="text-[10px] sm:text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    {t('accounts.utilization')}
                  </p>
                  <p className={`text-sm font-bold tabular-nums ${rawPct >= 100 ? 'text-rose-500' : 'text-foreground'}`}>{mask(formatPercent(rawPct, locale, { digits: 1 }))}</p>
                </div>
                <div className="h-2 bg-muted/60 rounded-full overflow-hidden mb-2">
                  <div
                    className={`h-full rounded-full transition-all ${utilizationColor(rawPct)}`}
                    style={{ width: `${pct}%` }}
                  />
                </div>
                <p className="text-xs text-muted-foreground tabular-nums mb-4">
                  {mask(formatCurrency(utilized ?? 0, account.currency, locale))}
                  {' / '}
                  {mask(formatCurrency(limit, account.currency, locale))}
                </p>
              </>
            )}
            <div className="grid grid-cols-2 gap-3 pt-3 border-t border-border">
              <div>
                <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-0.5">
                  {t('accounts.creditLimit')}
                </p>
                <p className="text-sm sm:text-base font-semibold tabular-nums text-foreground">
                  {limit != null ? mask(formatCurrency(limit, account.currency, locale)) : '—'}
                </p>
              </div>
              <div>
                {/* Closing date. For bill-driven cycles we derive it from the
                    bill's due_date + account.statement_close_day (handles
                    dynamic close days). For cycle-math cycles, filterTo is
                    the day before the close, so close = filterTo + 1. */}
                <p className="text-[10px] sm:text-xs font-medium text-muted-foreground mb-0.5">
                  {t('accounts.statementCloseDay')}
                </p>
                <p className="text-sm sm:text-base font-semibold tabular-nums text-foreground">
                  {activeBill
                    ? formatDateStr(closeDateForBill(activeBill.due_date, account.statement_close_day), dateLocale)
                    : (account.statement_close_day && filterTo
                        ? formatDateStr(format(addDays(parseISO(filterTo), 1), 'yyyy-MM-dd'), dateLocale)
                        : '—')}
                </p>
              </div>
            </div>
          </div>
        )
      })()}

      {account.type === 'loan' && (
        <LoanScheduleCard accountId={account.id} locale={locale} dateLocale={dateLocale} mask={mask} canWrite={canWrite} />
      )}

      {/* Balance / Cycle spending chart */}
      {(() => {
        const cycleEmpty = isCreditCard && chartData.length > 0 && chartData[chartData.length - 1].balance === 0
        const balances = chartData.map(d => d.balance)
        const dataMin = balances.length > 0 ? Math.min(...balances) : 0
        const dataMax = balances.length > 0 ? Math.max(...balances) : 0
        const flat = dataMin === 0 && dataMax === 0
        // The Y axis rounds its bounds outward to hundreds and the area path
        // is drawn down to that rounded floor, so the fill's gradient box
        // spans the axis domain, not the data. Deriving the zero split from
        // the data would put the colour flip at the wrong height: for a
        // series of [-680, 105] the real zero sits at 22% of the domain while
        // the data ratio says 13%. Keep both in step with the axis below.
        const domainMin = dataMin < 0 ? Math.floor(dataMin / 100) * 100 : 0
        const domainMax = dataMax === 0 ? 100 : Math.ceil(dataMax / 100) * 100
        const zeroFrac = domainMax === domainMin
          ? 1
          : Math.min(1, Math.max(0, domainMax / (domainMax - domainMin)))
        const crossesZero = dataMin < 0 && dataMax > 0
        // The line path never touches the baseline, so its gradient box is
        // the data extent rather than the domain.
        const strokeSplit = crossesZero
          ? Math.min(1, Math.max(0, dataMax / (dataMax - dataMin)))
          : 1
        const strokeSplitFrac = flat ? 1 : Math.min(1, strokeSplit + 0.01)
        const strokeSolid = dataMin >= 0 ? '#10B981' : '#F43F5E'
        const lastBalance = balances.length > 0 ? balances[balances.length - 1] : 0
        return (
      <div className="bg-card rounded-xl border border-border shadow-sm mb-6">
        <div className="px-5 pt-5 pb-3">
          <p className="text-base font-bold text-foreground">
            {isCreditCard ? t('accounts.cycleSpending') : t('dashboard.balanceFlow')}
          </p>
        </div>
        <div className="px-1 pb-4 h-[280px]">
          {chartLoading ? (
            <Skeleton className="h-full w-full" />
          ) : cycleEmpty ? (
            <div className="h-full w-full flex flex-col items-center justify-center gap-2 text-muted-foreground">
              <Clock className="h-8 w-8 opacity-40" />
              <p className="text-sm">{t('accounts.noChargesYet')}</p>
            </div>
          ) : chartData.length > 0 ? (
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart
                data={chartData}
                margin={{ top: 4, right: 8, left: 0, bottom: 0 }}
              >
                <defs>
                  {isCreditCard ? (
                    <linearGradient id="acctBalGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor="#F43F5E" stopOpacity={0.18} />
                      <stop offset="95%" stopColor="#F43F5E" stopOpacity={0.02} />
                    </linearGradient>
                  ) : (
                    <>
                      <linearGradient id="acctBalGrad" x1="0" y1="0" x2="0" y2="1">
                        {crossesZero || dataMin >= 0 ? (
                          <>
                            <stop offset="0%" stopColor="#10B981" stopOpacity={0.18} />
                            <stop offset={`${zeroFrac * 100}%`} stopColor="#10B981" stopOpacity={0.02} />
                          </>
                        ) : null}
                        {crossesZero || dataMax <= 0 ? (
                          <>
                            <stop offset={`${zeroFrac * 100}%`} stopColor="#F43F5E" stopOpacity={0.02} />
                            <stop offset="100%" stopColor="#F43F5E" stopOpacity={0.18} />
                          </>
                        ) : null}
                      </linearGradient>
                      {crossesZero && (
                        <linearGradient id="acctBalStroke" x1="0" y1="0" x2="0" y2="1">
                          <stop offset={`${strokeSplitFrac * 100}%`} stopColor="#10B981" />
                          <stop offset={`${strokeSplitFrac * 100}%`} stopColor="#F43F5E" />
                        </linearGradient>
                      )}
                    </>
                  )}
                </defs>
                <XAxis
                  dataKey="label"
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  interval="preserveStartEnd"
                  minTickGap={40}
                />
                <YAxis
                  tickFormatter={(v) => {
                    if (privacyMode) return ''
                    if (v === 0) return '0'
                    return formatCompactCurrency(v, displayCurrency, locale)
                  }}
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  width={64}
                  tickCount={5}
                  domain={[
                    (dataMin: number) => dataMin < 0 ? Math.floor(dataMin / 100) * 100 : 0,
                    (dataMax: number) => dataMax === 0 ? 100 : Math.ceil(dataMax / 100) * 100,
                  ]}
                />
                <Tooltip
                  formatter={(value) => [
                    value !== null ? (privacyMode ? MASK : formatCurrency(Number(value), displayCurrency, locale)) : '\u2014',
                    isCreditCard ? t('accounts.cycleSpending') : t('accounts.currentBalance'),
                  ]}
                  labelFormatter={(label) => label}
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
                  dataKey="balance"
                  stroke="none"
                  tooltipType="none"
                  fill={flat ? '#10B981' : 'url(#acctBalGrad)'}
                />
                <Line
                  type="monotone"
                  dataKey="balance"
                  stroke={isCreditCard ? '#F43F5E' : (crossesZero ? 'url(#acctBalStroke)' : strokeSolid)}
                  strokeWidth={2}
                  dot={false}
                  activeDot={{ r: 3, fill: isCreditCard ? '#F43F5E' : (lastBalance >= 0 ? '#10B981' : '#F43F5E') }}
                />
              </AreaChart>
            </ResponsiveContainer>
          ) : (
            <p className="text-muted-foreground text-sm text-center py-12">{t('dashboard.noData')}</p>
          )}
        </div>
      </div>
        )
      })()}

      {/* Transaction table */}
      <div className={cn(!dayBlocks && 'bg-card rounded-xl border border-border shadow-sm overflow-hidden')}>
        <div className={dayBlocks ? 'px-1 pb-3' : 'px-5 py-4 border-b border-border'}>
          <p className="font-semibold text-foreground">{t('transactions.title')}</p>
          {/* Shown with or without rows: a first partial import can still
              leave the opening-balance row. */}
          {partialSync && (
            <p className="mt-1 text-xs text-amber-700 dark:text-amber-300" data-testid="partial-sync-note">
              {t('accounts.syncFailure.partial_sync')}
            </p>
          )}
        </div>
        <div className="p-0">
          {txLoading ? (
            <div className="p-6 space-y-3">
              {Array.from({ length: 5 }).map((_, i) => <Skeleton key={i} className="h-10" />)}
            </div>
          ) : displayRows.length === 0 ? (
            <p className="p-6 text-center text-muted-foreground">{t('accounts.noTransactions')}</p>
          ) : isMobile ? (
            <div className="flex flex-col gap-3.5">
              {groupedByDate.map((group) => (
                <MobileDayGroup key={group.date} date={group.date} locale={dateLocale}>
                  {group.items.map((tx) => (
                    <MobileTransactionRow
                      key={tx.id}
                      tx={tx}
                      account={account}
                      groupNameById={groupNameById}
                      selected={false}
                      selectable={false}
                      canWrite={canWrite}
                      highlighted={false}
                      locale={locale}
                      dateLocale={dateLocale}
                      userCurrency={userCurrency}
                      onSelect={() => {}}
                      showPayee
                      localizeOpeningBalance
                      onClick={(clickedTx, returnFocusTo) => {
                        // The opening-balance row is synthetic; the desktop
                        // table makes it non-clickable and mobile must match.
                        if (clickedTx.source === 'opening_balance') return
                        if (!clickedTx.is_shared && canWrite) {
                          editorReturnFocus.current = returnFocusTo ?? null
                          setEditingTx(clickedTx)
                          setDialogOpen(true)
                        }
                      }}
                    />
                  ))}
                </MobileDayGroup>
              ))}
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b">
                    <th className="px-2 sm:px-4 py-3 text-start font-medium whitespace-nowrap">{t('transactions.date')}</th>
                    <th className="px-2 sm:px-4 py-3 text-start font-medium">{t('transactions.description')}</th>
                    <th className="px-2 sm:px-4 py-3 text-start font-medium hidden md:table-cell whitespace-nowrap">{t('transactions.category')}</th>
                    <th className="px-2 sm:px-4 py-3 text-end font-medium whitespace-nowrap">{t('transactions.amount')}</th>
                    <th className="px-2 sm:px-4 py-3 text-end font-medium hidden sm:table-cell whitespace-nowrap">{t('accounts.runningBalance')}</th>
                  </tr>
                </thead>
                <tbody>
                  {displayRows.map((tx) => {
                    const isOpening = tx.source === 'opening_balance'
                    const isTransfer = isTransferTransaction(tx)
                    const isIgnored = tx.is_ignored
                    const isVirtual = tx.virtual === true
                    return (
                      <tr
                        key={tx.id}
                        className={`border-b last:border-0 transition-colors ${isOpening ? 'bg-muted/60' : (canWrite && !isVirtual) ? 'hover:bg-muted cursor-pointer' : ''} ${isVirtual ? 'opacity-80' : ''}`}
                        onClick={() => {
                          if (!isOpening && !isVirtual && canWrite) {
                            setEditingTx(tx)
                            setDialogOpen(true)
                          }
                        }}
                      >
                        <td className="px-3 sm:px-4 py-3 text-xs text-muted-foreground whitespace-nowrap">
                          {formatDateStr(tx.date, dateLocale)}
                          <div><ReportingDateBadge tx={tx} locale={dateLocale} /></div>
                        </td>
                        <td className="px-3 sm:px-4 py-3 w-full max-w-0">
                          <div className="flex items-center gap-1.5 min-w-0">
                            <span className="font-semibold text-foreground text-sm truncate">{transactionDescription(tx.description, tx.source, t)}</span>
                            <div className="flex items-center gap-1 shrink-0">
                            {isTransfer && (
                              <span className="ms-2 inline-flex items-center gap-1 text-xs text-blue-600 font-normal bg-blue-50 border border-blue-200 rounded px-1.5 py-0.5">
                                <ArrowLeftRight className="h-3 w-3" />
                                {t('transactions.transfer')}
                                <span title={t('transactions.transferTooltip')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
                              </span>
                            )}
                            {isIgnored && (
                              <span className="ms-2 inline-flex items-center gap-1 text-xs text-gray-600 font-normal bg-gray-100 border border-gray-200 rounded px-1.5 py-0.5">
                                <EyeClosed className="h-3 w-3" />
                                {t('transactions.ignored')}
                                <span title={t('transactions.ignoreTransferHint')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
                              </span>
                            )}
                            {isVirtual && (
                              <ProjectedTransactionBadge />
                            )}
                            {tx.recurring_transaction_id != null && !isVirtual && (
                              <span
                                className="text-[10px] font-semibold uppercase tracking-wide text-primary bg-primary/5 border border-primary/10 px-1.5 py-0.5 rounded-full shrink-0"
                                title={t('transactions.recurringLinkedTooltip')}
                              >
                                {t('transactions.recurringBadge')}
                              </span>
                            )}
                            {tx.installment_number != null && tx.total_installments != null && (
                              <span
                                className="ms-2 inline-flex items-center text-[10px] font-bold tabular-nums text-amber-700 dark:text-amber-400 bg-amber-100 dark:bg-amber-500/20 border border-amber-200 dark:border-amber-500/30 px-1.5 py-0.5 rounded-full"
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
                            {tx.effective_bill_date && (
                              <span
                                className="ms-2 inline-flex items-center gap-1 text-xs text-violet-600 dark:text-violet-400 font-normal bg-violet-50 dark:bg-violet-500/10 border border-violet-200 dark:border-violet-500/30 rounded px-1.5 py-0.5"
                                title={t('transactions.billOverrideTooltip', 'Movida para a fatura com vencimento em {{date}}', { date: formatDateStr(tx.effective_bill_date, dateLocale) })}
                              >
                                <CalendarClock className="h-3 w-3" />
                                {formatDateStr(tx.effective_bill_date, dateLocale)}
                              </span>
                            )}
                            {(tx.attachment_count ?? 0) > 0 && (
                              <Paperclip size={12} className="ms-2 inline text-muted-foreground" />
                            )}
                            </div>
                          </div>
                          {(tx.payee_name || tx.payee) && (tx.payee_name || tx.payee) !== tx.description && (
                            <p className="text-xs text-muted-foreground mt-0.5 truncate">{tx.payee_name || tx.payee}</p>
                          )}
                        </td>
                        <td className="px-4 py-3 hidden md:table-cell whitespace-nowrap">
                          {isSplitByCategory(tx) ? (
                            <span className="flex items-center gap-1.5 whitespace-nowrap">
                              <TransactionCategoryIcon tx={tx} size="sm" />
                              <CategorySplitBadge tx={tx} />
                            </span>
                          ) : tx.category ? (
                            <span className="flex items-center gap-1.5 whitespace-nowrap">
                              <CategoryIcon icon={tx.category.icon} color={tx.category.color} size="sm" />
                              {/* A long custom name stays on one line, capped so the
                                  description and Balance columns keep their room. */}
                              <Hint label={tx.category.name}>
                                <span
                                  tabIndex={0}
                                  className="max-w-24 xl:max-w-40 min-w-0 truncate rounded-sm text-sm text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                >
                                  {tx.category.name}
                                </span>
                              </Hint>
                            </span>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </td>
                        <td className={`px-2 sm:px-4 py-3 text-end text-xs sm:text-sm font-semibold tabular-nums whitespace-nowrap ${tx.is_ignored ? 'text-gray-500' : tx.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'}`}>
                          <span dir="ltr">{mask(`${tx.is_ignored ? ' ' : tx.type === 'credit' ? '+' : '-'}${formatCurrency(Math.abs(Number(tx.amount)), tx.currency, locale)}`)}</span>
                          {tx.currency !== userCurrency && tx.amount_primary != null && (
                            <span className="block text-[10px] text-muted-foreground tabular-nums">
                              {mask(formatCurrency(Math.abs(tx.amount_primary), userCurrency, locale))}
                            </span>
                          )}
                        </td>
                        {/* A card's column holds the balance, not cycle spend,
                            so debt is negative here like everywhere else (#920). */}
                        <td className={`px-4 py-3 text-end tabular-nums text-sm hidden sm:table-cell whitespace-nowrap ${tx.runningBalance < 0 ? 'text-rose-500' : 'text-muted-foreground'}`}>
                          {mask(formatCurrency(tx.runningBalance, displayCurrency, locale))}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
          {!isCreditCard && ledger.hasNextPage && (
            <button
              type="button"
              className={cn(
                'w-full px-4 py-2.5 text-xs font-medium text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:cursor-not-allowed disabled:opacity-50',
                dayBlocks ? cn(MOBILE_LIST_CARD, 'mt-3.5') : 'border-t border-border',
              )}
              disabled={ledger.isFetchingNextPage}
              onClick={() => ledger.fetchNextPage()}
            >
              {ledger.isFetchingNextPage
                ? t('common.loading')
                : t('common.showMore', {
                    count: Math.min(TRANSACTIONS_PAGE_SIZE, ledgerTotal - (ledgerItems?.length ?? 0)),
                  })}
            </button>
          )}
        </div>
      </div>

      <TransactionDialog
        open={dialogOpen}
        returnFocusRef={editorReturnFocus}
        onClose={() => {
          setDialogOpen(false)
          setEditingTx(null)
          setDuplicateDraft(null)
          createMutation.reset()
        }}
        transaction={editingTx}
        duplicateDraft={duplicateDraft}
        formResetKey={formResetKey}
        defaultAccountId={id}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        accounts={accountsList ?? []}
        onSave={(data, recurringData, installmentData, pendingFiles, action) => {
          if (editingTx) {
            updateMutation.mutate({ id: editingTx.id, ...data })
          } else {
            createTransaction(data, recurringData, installmentData, pendingFiles, action)
          }
        }}
        onDelete={editingTx ? (applyTo) => deleteMutation.mutate({ id: editingTx.id, applyTo }) : undefined}
        onUnlinkTransfer={(pairId) => unlinkTransferMutation.mutate(pairId)}
        loading={createMutation.isPending || updateMutation.isPending || deleteMutation.isPending || unlinkTransferMutation.isPending}
        error={createMutation.error ? extractApiError(createMutation.error) : updateMutation.error ? extractApiError(updateMutation.error) : null}
        isSynced={editingTx?.source === 'sync'}
      />

      <TransferDialog
        open={transferDialogOpen}
        onClose={() => setTransferDialogOpen(false)}
        accounts={accountsList ?? []}
        onSave={(data) => transferMutation.mutate(data)}
        loading={transferMutation.isPending}
        defaultFromAccountId={id}
      />

      {/* Mounted only while open, so every opening starts empty. */}
      {adjustBalanceOpen && (
        <BalanceAdjustmentDialog open onClose={() => setAdjustBalanceOpen(false)} account={account} />
      )}

      {account && (
        <CreditCardSettingsDialog
          open={ccSettingsOpen}
          onClose={() => setCcSettingsOpen(false)}
          account={account}
          linkedCards={linkedCardsQuery.data ?? []}
          linkedCardsLoading={linkedCardsQuery.isLoading}
          linkedCardsError={linkedCardsQuery.isError}
          onRetryLinkedCards={() => void linkedCardsQuery.refetch()}
          onSave={(settings, cards) => ccSettingsMutation.mutate({ settings, cards })}
          loading={ccSettingsMutation.isPending}
        />
      )}
    </div>
  )
}

/** The card's limit is money: cents, never below zero. */
const LIMIT_BOUNDS = { places: 2, min: 0 }

export function CreditCardSettingsDialog({
  open,
  onClose,
  account,
  linkedCards,
  linkedCardsLoading,
  linkedCardsError,
  onRetryLinkedCards,
  onSave,
  loading,
}: {
  open: boolean
  onClose: () => void
  account: { credit_limit: number | null; statement_close_day: number | null; payment_due_day: number | null }
  linkedCards: AccountCard[]
  linkedCardsLoading: boolean
  linkedCardsError: boolean
  onRetryLinkedCards: () => void
  onSave: (
    settings: { credit_limit: number | null; statement_close_day: number | null; payment_due_day: number | null },
    cards: { id: string; label: string }[],
  ) => void
  loading: boolean
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  // The limit is read in the workspace's format: until it loads the field
  // and Save wait, and the saved limit is written again once it lands (#2518).
  const localeSettled = useDisplayLocaleSettled()
  const [creditLimit, setCreditLimit] = useState('')
  const [closeDay, setCloseDay] = useState('')
  const [dueDay, setDueDay] = useState('')
  const [cardLabels, setCardLabels] = useState<Record<string, string>>({})
  // Only labels the user touched are sent, so saving the limit never
  // overwrites a label someone else changed after this dialog opened.
  const [editedCardIds, setEditedCardIds] = useState<Set<string>>(() => new Set())

  const formKey = JSON.stringify([
    open,
    account.credit_limit,
    account.statement_close_day,
    account.payment_due_day,
  ])
  const [previousFormKey, setPreviousFormKey] = useState<string | null>(null)
  // The locale the limit text was written in. When the format lands later
  // the limit is written again in it, keeping the number it meant, and the
  // day fields keep what the user typed meanwhile.
  const [limitLocale, setLimitLocale] = useState(locale)
  // A limit that did not read before a format change and would read after
  // it stays refused until edited (see relocaleDraft).
  const [staleLimit, setStaleLimit] = useState<string | null>(null)
  const limitStale = staleLimit !== null && creditLimit === staleLimit
  if (formKey !== previousFormKey) {
    setPreviousFormKey(formKey)
    if (open) {
      setCreditLimit(amountText(account.credit_limit, locale))
      setLimitLocale(locale)
      setStaleLimit(null)
      setCloseDay(account.statement_close_day != null ? String(account.statement_close_day) : '')
      setDueDay(account.payment_due_day != null ? String(account.payment_due_day) : '')
    }
  } else if (open && limitLocale !== locale) {
    setLimitLocale(locale)
    if (!limitStale) {
      const { text, stale } = relocaleDraft(creditLimit, limitLocale, locale, LIMIT_BOUNDS.places)
      setCreditLimit(text)
      setStaleLimit(stale ? text : null)
    }
  }

  // Seed label drafts only when the dialog opens. A refresh after a partial
  // save must not reset what the user typed before retrying.
  const wasOpenRef = useRef(false)
  useEffect(() => {
    if (open && !wasOpenRef.current) {
      setCardLabels(Object.fromEntries(linkedCards.map((card) => [card.id, card.label ?? ''])))
      setEditedCardIds(new Set())
    }
    wasOpenRef.current = open
  }, [open, linkedCards])

  // Cards can arrive after the dialog opens. Add their labels without
  // resetting what the user already typed in the settings fields.
  useEffect(() => {
    setCardLabels((current) => {
      let next: Record<string, string> | null = null
      for (const card of linkedCards) {
        if (card.id in current) continue
        next ??= { ...current }
        next[card.id] = card.label ?? ''
      }
      return next ?? current
    })
  }, [linkedCards])

  const limitReadable = localeSettled && !limitStale && !unreadableAmount(creditLimit, locale, LIMIT_BOUNDS)

  const parseDay = (v: string): number | null => {
    const n = parseInt(v, 10)
    return Number.isFinite(n) && n >= 1 && n <= 31 ? n : null
  }

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('accounts.typeCreditCard')}</DialogTitle>
        </DialogHeader>
        <form
          onSubmit={(e) => {
            e.preventDefault()
            if (!limitReadable) return
            onSave(
              {
                credit_limit: readAmount(creditLimit, locale, LIMIT_BOUNDS),
                statement_close_day: parseDay(closeDay),
                payment_due_day: parseDay(dueDay),
              },
              linkedCards
                .filter((card) => editedCardIds.has(card.id))
                .map((card) => ({ id: card.id, label: cardLabels[card.id] ?? '' })),
            )
          }}
          className="space-y-4"
        >
          {(!account.statement_close_day || !account.payment_due_day) && (
            <p className="text-xs text-muted-foreground leading-relaxed">
              {t('accounts.ccSettingsHint')}
            </p>
          )}
          <div className="space-y-2">
            <AmountField
              label={t('accounts.creditLimit')}
              value={creditLimit}
              onChange={setCreditLimit}
              locale={locale}
              bounds={LIMIT_BOUNDS}
              stale={limitStale}
              disabled={!localeSettled}
              placeholder={formatAmountInput(0, locale, 2, 2)}
            />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label>{t('accounts.statementCloseDay')}</Label>
              <Input
                type="number"
                min="1"
                max="31"
                value={closeDay}
                onChange={(e) => setCloseDay(e.target.value)}
                placeholder={t('accounts.dayOfMonthHint')}
              />
            </div>
            <div className="space-y-2">
              <Label>{t('accounts.paymentDueDay')}</Label>
              <Input
                type="number"
                min="1"
                max="31"
                value={dueDay}
                onChange={(e) => setDueDay(e.target.value)}
                placeholder={t('accounts.dayOfMonthHint')}
              />
            </div>
          </div>
          <div className="border-t border-border pt-4 space-y-3">
            <div>
              <Label>{t('accounts.linkedCards')}</Label>
              <p className="text-xs text-muted-foreground mt-1">{t('accounts.linkedCardsHint')}</p>
            </div>
            {linkedCardsLoading ? (
              <p className="text-sm text-muted-foreground">{t('common.loading')}</p>
            ) : linkedCardsError ? (
              <div className="flex items-center gap-3">
                <p className="text-sm text-destructive">{t('common.error')}</p>
                <Button type="button" variant="outline" size="sm" onClick={onRetryLinkedCards}>
                  {t('common.retry')}
                </Button>
              </div>
            ) : linkedCards.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t('accounts.noLinkedCards')}</p>
            ) : (
              <div className="overflow-hidden rounded-lg border border-border">
                <div className="hidden grid-cols-[minmax(0,1fr)_minmax(180px,1.2fr)] gap-4 bg-muted/40 px-3 py-2 sm:grid">
                  <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                    {t('transactions.card')}
                  </span>
                  <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                    {t('accounts.cardLabel')}
                  </span>
                </div>
                <div className="max-h-72 divide-y divide-border overflow-y-auto">
                  {linkedCards.map((card) => {
                    const inputId = `linked-card-label-${card.id}`
                    return (
                      <div
                        key={card.id}
                        className="grid gap-2 px-3 py-3 sm:grid-cols-[minmax(0,1fr)_minmax(180px,1.2fr)] sm:items-center sm:gap-4"
                      >
                        <div className="flex min-w-0 items-center gap-2.5">
                          <div className="flex size-9 shrink-0 items-center justify-center rounded-md bg-primary/10 text-primary">
                            <CreditCard className="size-4" aria-hidden="true" />
                          </div>
                          <span className="truncate text-sm font-medium tabular-nums">
                            {t('accounts.cardEnding', { number: card.masked_number })}
                          </span>
                        </div>
                        <div>
                          <Label className="sr-only" htmlFor={inputId}>
                            {t('accounts.cardLabel')}: {t('accounts.cardEnding', { number: card.masked_number })}
                          </Label>
                          <Input
                            id={inputId}
                            value={cardLabels[card.id] ?? ''}
                            onChange={(event) => {
                              const value = event.target.value
                              setCardLabels((current) => ({ ...current, [card.id]: value }))
                              setEditedCardIds((current) => new Set(current).add(card.id))
                            }}
                            placeholder={t('accounts.cardLabelPlaceholder')}
                            maxLength={80}
                            disabled={loading}
                          />
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              {t('common.cancel')}
            </Button>
            <Button type="submit" disabled={loading || !limitReadable}>
              {loading ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
