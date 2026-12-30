import { useEffect, useRef, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDateLocale } from '@/hooks/use-display-locale'
import { useQuery } from '@tanstack/react-query'
import { transactions as transactionsApi, dashboard, admin } from '@/lib/api'
import { AlertTriangle, ChevronRight, Clock, Info, Paperclip, X } from 'lucide-react'
import { CategoryIcon } from '@/components/category-icon'
import { TransactionCategoryIcon } from '@/components/category-lines-display'
import { isSplitByCategory } from '@/lib/category-lines'
import { ProjectedTransactionBadge } from '@/components/projected-transaction-badge'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { listDate } from '@/lib/list-date'
import { sumDrillDownTotals } from '@/lib/drill-down-totals'
import { hasOpenDialog, isInsideOverlayLayer } from '@/lib/overlay-layers'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useAuth } from '@/contexts/auth-context'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { CategorySelect } from '@/components/category-select'
import type { Account, Category, CategoryGroup, Transaction } from '@/types'
import { formatCurrency, formatOutflow } from '@/lib/format'
import { getAccountLabel } from '@/lib/account-utils'

export type DrillDownFilter = {
  title: string
  category_id?: string
  // Any of several categories (e.g. every category of a group).
  category_ids?: string[]
  uncategorized?: boolean
  // With `uncategorized`, also list the viewer's shares of expenses from
  // other workspaces: their categories live there, so reports count them
  // as uncategorized here.
  sharedAsUncategorized?: boolean
  // Leave out the viewer's shares of expenses from other workspaces. A queue
  // the viewer clears from this workspace sets it: the write that would clear
  // such a row belongs to its own workspace, so it would stay pending here.
  workspaceOnly?: boolean
  // Leave out rows of closed accounts. The dashboard's categorize counter
  // does not count them, so the list it opens leaves them out as well; report
  // drill-downs keep them, as their totals still include that history.
  openAccountsOnly?: boolean
  account_id?: string
  // Scope to a set of accounts (e.g. the active collection's accounts).
  account_ids?: string[]
  // `income` and `expense` list what each dashboard card counts (#1177): a
  // credit filed in a spending category is money back and lists, and comes
  // off the total, with the expenses.
  type?: 'credit' | 'debit' | 'income' | 'expense'
  from?: string
  to?: string
  // Leave out the recurring projections, for views that only count what
  // already happened.
  realizedOnly?: boolean
  // Count only the viewer's share of a split expense, as budgets and the
  // statement do, instead of the full amount that hit the account.
  ownShare?: boolean
  // Count only the viewer's share of a split credit, and take off what was
  // settled or reimbursed, as the dashboard's cards and budgets do.
  ownShareCredits?: boolean
  // Total the panel as credits minus debits, for rows that show a net amount.
  netTotal?: boolean
  // Count card purchases this way instead of the instance's accounting mode.
  accountingMode?: 'cash' | 'accrual'
  // Write the totals as the expenses card writes its figure: a minus for
  // money out, a plus when more came back than went out (#1049).
  outflowTotal?: boolean
}

type DisplayItem = {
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
  isPending: boolean
  attachmentCount: number
  transaction: Transaction | null
  /** Full amount of a split row when only one of its parts is listed. */
  partOf: number | null
}

/** Categorize uncategorized rows in place; the host saves and refreshes. */
export type DrillDownQuickCategorize = {
  categories: Category[]
  groups: CategoryGroup[]
  onCategorize: (tx: Transaction, categoryId: string) => Promise<unknown>
}

function canQuickCategorize(tx: Transaction | null): tx is Transaction {
  return !!tx && !tx.category_id && !tx.is_shared && !isSplitByCategory(tx)
}

export function TransactionDrillDown({
  filter,
  onClose,
  onTransactionClick,
  useViewerShare = false,
  quickCategorize,
  accounts,
}: {
  filter: DrillDownFilter | null
  onClose: () => void
  /** `queue` lists the panel's transactions in order, for stepping to the next one. */
  onTransactionClick?: (tx: Transaction, queue: Transaction[]) => void
  useViewerShare?: boolean
  quickCategorize?: DrillDownQuickCategorize
  /** Names each row's account, unless the panel lists a single account. */
  accounts?: Account[]
}) {
  const { t } = useTranslation()
  // Rows being saved, so a second pick can't race the first.
  const [savingIds, setSavingIds] = useState<ReadonlySet<string>>(() => new Set())

  const handleQuickCategorize = async (tx: Transaction, categoryId: string) => {
    if (!quickCategorize || !categoryId || savingIds.has(tx.id)) return
    setSavingIds((prev) => new Set(prev).add(tx.id))
    try {
      await quickCategorize.onCategorize(tx, categoryId)
    } catch {
      // The host reports the error; the row stays as it was.
    } finally {
      setSavingIds((prev) => {
        const next = new Set(prev)
        next.delete(tx.id)
        return next
      })
    }
  }
  const { user } = useAuth()
  const { mask } = usePrivacyMode()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const panelRef = useRef<HTMLDivElement>(null)
  // A future month has no realized days when the range ends at today.
  const emptyScope = filter?.account_ids?.length === 0 || !!(filter?.from && filter.to && filter.from > filter.to)

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['drill-down', filter],
    queryFn: async () => {
      const params = {
        category_id: filter?.category_id,
        category_ids: filter?.category_ids,
        uncategorized: filter?.uncategorized,
        shared_as_uncategorized: filter?.sharedAsUncategorized,
        workspace_only: filter?.workspaceOnly,
        open_accounts_only: filter?.openAccountsOnly,
        account_id: filter?.account_id,
        account_ids: filter?.account_ids,
        type: filter?.type,
        from: filter?.from,
        to: filter?.to,
        status: filter?.realizedOnly ? 'posted' : undefined,
        limit: 200,
        user_pnl_only: true,
        accounting_mode: filter?.accountingMode,
      }
      const first = await transactionsApi.list({ ...params, page: 1 })
      const items = [...first.items]
      for (let page = 2; items.length < first.total; page++) {
        const next = await transactionsApi.list({ ...params, page })
        // Never silently present a truncated list and total as complete.
        if (next.items.length === 0) throw new Error('Incomplete transaction response')
        items.push(...next.items)
      }
      return { ...first, items }
    },
    enabled: !!filter && !emptyScope,
  })

  // Derive month param from filter.from for projected transactions
  const monthParam = filter?.from ? filter.from.slice(0, 7) + '-01' : undefined
  const includeProjections = !!monthParam && !emptyScope && !filter?.realizedOnly

  const { data: projectedTxs, isLoading: projectionsLoading, isError: projectionsError, refetch: refetchProjections } = useQuery({
    queryKey: ['dashboard', 'projected-transactions', monthParam, filter?.accountingMode],
    queryFn: () => dashboard.projectedTransactions({ month: monthParam, accounting_mode: filter?.accountingMode }),
    enabled: includeProjections,
  })

  const { data: accountingModeData } = useQuery({
    queryKey: ['admin', 'accounting-mode'],
    queryFn: () => admin.accountingMode(),
    staleTime: 5 * 60 * 1000,
  })
  const isAccrual = (filter?.accountingMode ?? accountingModeData?.mode) === 'accrual'
  const loading = (!emptyScope && isLoading) || (includeProjections && projectionsLoading)
  const loadError = (!emptyScope && isError) || (includeProjections && projectionsError)

  // Merge real + projected transactions, filtering projected by drill-down criteria
  const displayItems = useMemo((): DisplayItem[] => {
    const items: DisplayItem[] = []
    if (emptyScope) return items

    for (const tx of data?.items ?? []) {
      // Category splits and group splits are mutually exclusive in the API.
      // Keep the category-matched part and its converted amount authoritative;
      // otherwise apply the viewer's group share for unfiltered Budgets.
      const isPart = tx.matched_amount != null
      // The lines behind the listed part: those a category filter matched,
      // or, in the Income and Expenses drill-downs (no category filter), the
      // lines left after transfer-like and ignored categories, as the cards
      // count them. The row names their category when there is only one.
      const lines = tx.category_lines ?? []
      const listedLines = !isPart
        ? []
        : filter?.category_id
          ? lines.filter((line) => line.category_id === filter.category_id)
          : filter?.category_ids
            ? lines.filter((line) => filter.category_ids!.includes(line.category_id))
            : lines.filter((line) => !line.category?.treat_as_transfer && !line.category?.is_ignored
              && (tx.type !== 'credit' || (filter?.type !== 'income' && filter?.type !== 'expense')
                || !!line.category?.is_income === (filter.type === 'income')))
      const matchedLine = new Set(listedLines.map((line) => line.category_id)).size === 1
        ? listedLines[0]
        : undefined
      const parentAmount = Number(tx.amount)
      const parentPrimary = tx.amount_primary != null ? Number(tx.amount_primary) : null
      // Budgets (useViewerShare): the viewer's group share as the API tags it.
      const viewerShare = useViewerShare && tx.viewer_share != null ? Number(tx.viewer_share) : null
      // The statement and the dashboard cards (ownShare): only the viewer's
      // part of a split expense (and, with ownShareCredits, of a split credit),
      // the way the backend counts it: a member in the split keeps their own
      // share, the owner the amount less everyone else's shares, and anyone
      // else the full amount.
      const splits = tx.splits ?? []
      // A credit's settled part is a payback, not income, as on the card.
      const settled = tx.type === 'credit'
        ? (tx.settled_by ?? []).reduce((sum, s) => sum + Number(s.amount), 0)
        : 0
      const countsShare = tx.type === 'debit' ? !!filter?.ownShare : tx.type === 'credit' && !!filter?.ownShareCredits
      const ownShare = viewerShare != null || !countsShare
        ? null
        : tx.is_shared
          ? Number(tx.viewer_share ?? 0)
          : (splits.length > 0 || settled > 0) && tx.user_id === user?.id
            ? parentAmount - (splits.reduce((sum, s) => sum + Number(s.share_amount), 0) - Number(tx.viewer_share ?? 0)) - settled
            : null
      const share = viewerShare ?? ownShare
      // What reimbursements take off the row in this total, and settlements off
      // a listed part; the API works it out the way the totals do. Each amount
      // on its own: one can round to nothing while the other is worth cents.
      const reimbursed = filter?.ownShareCredits ? Number(tx.reimbursed_part ?? 0) : 0
      const reimbursedPrimary = filter?.ownShareCredits ? Number(tx.reimbursed_part_primary ?? 0) : 0
      const fullAmount = isPart ? Number(tx.matched_amount) : share ?? parentAmount
      const amount = reimbursed ? Math.abs(fullAmount) - reimbursed : fullAmount
      // Shares are in the row's own currency, so the primary amount scales
      // by the same ratio.
      const fullPrimary = isPart
        ? tx.matched_amount_primary != null ? Number(tx.matched_amount_primary) : null
        : share == null ? parentPrimary
          : share === 0 ? 0 : parentPrimary != null && parentAmount !== 0
            ? parentPrimary * Math.abs(share / parentAmount)
            : null
      const amountPrimary = reimbursedPrimary && fullPrimary != null
        ? Math.abs(fullPrimary) - reimbursedPrimary
        : fullPrimary
      // A row the user's part is nothing of (a credit paid back in full, an
      // expense split entirely to others) adds nothing to the total; listing
      // it at 0 only pushes down the rows that make it up. Only where the
      // list counts the user's own part (the dashboard and the statement);
      // Budgets keeps listing them as it did.
      const nothingLeft = Math.abs(amount) < 0.005 && Math.abs(amountPrimary ?? 0) < 0.005
      if (filter?.ownShare && nothingLeft && ((!isPart && share != null) || reimbursed)) continue
      items.push({
        key: tx.id,
        description: tx.description,
        date: listDate(tx),
        // The excess of a row paid back more than in full counts on the other side.
        type: (!tx.reimbursement_excess ? tx.type : tx.type === 'debit' ? 'credit' : 'debit') as 'debit' | 'credit',
        amount,
        amountPrimary,
        currency: tx.currency,
        categoryIcon: (matchedLine?.category ?? tx.category)?.icon ?? null,
        categoryName: (matchedLine?.category ?? tx.category)?.name ?? null,
        categoryColor: (matchedLine?.category ?? tx.category)?.color ?? null,
        accountId: tx.account_id ?? null,
        isProjected: false,
        isPending: tx.status === 'pending',
        attachmentCount: tx.attachment_count ?? 0,
        transaction: tx,
        partOf: isPart || reimbursed || reimbursedPrimary || (share != null && Math.abs(share) !== Math.abs(parentAmount))
          ? Math.abs(parentAmount)
          : null,
      })
    }

    // A disabled query can still hand back what the dashboard cached.
    for (const pt of includeProjections ? projectedTxs ?? [] : []) {
      // Filter projected txs by drill-down criteria
      if (filter?.account_id && pt.account_id !== filter.account_id) continue
      if (filter?.account_ids && (!pt.account_id || !filter.account_ids.includes(pt.account_id))) continue
      const inFilterType = (direction?: 'income' | 'expense') =>
        filter?.type === 'income' || filter?.type === 'expense'
          ? (direction ?? (pt.type === 'credit' ? 'income' : 'expense')) === filter.type
          : !filter?.type || pt.type === filter.type
      if (!pt.has_category_lines && !inFilterType(pt.pnl_direction)) continue
      // A split template counts in a category through its part there, and in
      // income or expenses through the parts on that side.
      const parts = pt.has_category_lines
        ? (pt.category_lines ?? []).filter((part) => inFilterType(part.pnl_direction))
        : []
      // Every part ignored: the template counts nowhere, so it lists nowhere.
      if (pt.has_category_lines && !parts.length) continue
      const matchedParts = filter?.category_id
        ? parts.filter((part) => part.category_id === filter.category_id)
        : []
      if (filter?.category_id && !matchedParts.length && String(pt.category_id) !== filter.category_id) continue
      if (filter?.category_ids && !parts.some((part) => filter.category_ids!.includes(part.category_id)) && !filter.category_ids.includes(String(pt.category_id))) continue
      if (filter?.uncategorized && (pt.category_id != null || parts.length)) continue
      const ptDate = pt.reporting_date ?? pt.date
      if (filter?.from && ptDate < filter.from) continue
      if (filter?.to && ptDate > filter.to) continue
      if (!filter?.category_id && parts.length) {
        // Income and expense views count only the parts that are income or
        // expense, as the projected totals do.
        const counted = parts.filter((part) => !part.treat_as_transfer)
        const share = counted.reduce((sum, part) => sum + part.amount, 0)
        if (!share) continue
        const ratio = pt.amount ? share / Math.abs(pt.amount) : 0
        items.push({
          key: `proj-${pt.recurring_id}-${pt.date}`,
          description: pt.description,
          date: ptDate,
          type: pt.type,
          amount: share,
          amountPrimary: pt.amount_primary != null ? pt.amount_primary * ratio : null,
          currency: pt.currency,
          categoryIcon: null,
          categoryName: null,
          categoryColor: null,
          accountId: pt.account_id ?? null,
          isProjected: true,
          isPending: false,
          attachmentCount: 0,
          partOf: share !== Math.abs(pt.amount) ? Math.abs(pt.amount) : null,
          transaction: null,
        })
        continue
      }
      if (matchedParts.length) {
        const share = matchedParts.reduce((sum, part) => sum + part.amount, 0)
        const ratio = pt.amount ? share / Math.abs(pt.amount) : 0
        items.push({
          key: `proj-${pt.recurring_id}-${pt.date}`,
          description: pt.description,
          date: ptDate,
          type: pt.type,
          amount: share,
          amountPrimary: pt.amount_primary != null ? pt.amount_primary * ratio : null,
          currency: pt.currency,
          categoryIcon: matchedParts[0].category_icon,
          categoryName: matchedParts[0].category_name,
          categoryColor: matchedParts[0].category_color,
          accountId: pt.account_id ?? null,
          isProjected: true,
          isPending: false,
          attachmentCount: 0,
          partOf: Math.abs(pt.amount),
          transaction: null,
        })
        continue
      }

      items.push({
        key: `proj-${pt.recurring_id}-${pt.date}`,
        description: pt.description,
        date: ptDate,
        type: pt.type,
        amount: pt.amount,
        amountPrimary: pt.amount_primary ?? null,
        currency: pt.currency,
        categoryIcon: pt.category_icon,
        categoryName: pt.category_name,
        categoryColor: pt.category_color ?? null,
        accountId: pt.account_id ?? null,
        isProjected: true,
        isPending: false,
        attachmentCount: 0,
        partOf: null,
        transaction: null,
      })
    }

    items.sort((a, b) => a.date.localeCompare(b.date))
    return items
  }, [data, projectedTxs, filter, emptyScope, includeProjections, useViewerShare, user?.id])

  const accountLabels = useMemo(
    () => new Map(
      // One account needs no name on every row.
      filter?.account_id ? [] : (accounts ?? []).map((account) => [account.id, getAccountLabel(account)]),
    ),
    [accounts, filter?.account_id],
  )

  const queue = useMemo(
    () => displayItems.flatMap((item) => (!item.isProjected && item.transaction ? [item.transaction] : [])),
    [displayItems],
  )

  const isOpen = !!filter
  useEffect(() => {
    if (!isOpen) return
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    panelRef.current?.focus()
    return () => { opener?.focus() }
  }, [isOpen])

  // Close on Escape, unless the key belongs to a dialog opened from the
  // panel (Radix marks the Escape it handled as defaultPrevented).
  useEffect(() => {
    if (!filter) return
    const handleKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || hasOpenDialog()) return
      onClose()
    }
    document.addEventListener('keydown', handleKey)
    return () => document.removeEventListener('keydown', handleKey)
  }, [filter, onClose])

  // Close on click outside. The transaction dialog opened from a row, and its
  // popovers and selects, are portaled to the body; clicks there keep the
  // panel open so the next row can be edited once the dialog closes.
  useEffect(() => {
    if (!filter) return
    const handleClick = (e: MouseEvent) => {
      if (!panelRef.current || panelRef.current.contains(e.target as Node)) return
      if (isInsideOverlayLayer(e.target) || hasOpenDialog()) return
      onClose()
    }
    // Delay to avoid closing immediately from the click that opened it
    const timer = setTimeout(() => {
      document.addEventListener('mousedown', handleClick)
    }, 100)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('mousedown', handleClick)
    }
  }, [filter, onClose])

  // Sum in user's primary currency. For foreign-currency rows we need
  // amount_primary; if it's missing we can't convert, so skip the row
  // instead of adding a raw foreign amount as if it were primary. This
  // matches how get_summary computes monthly_*_primary on the backend.
  const { absTotal, netTotal, postedTotal, pendingTotal, projectedTotal } =
    sumDrillDownTotals(displayItems, userCurrency, filter?.type === 'expense' ? 'credit' : undefined)
  // Refunds can reduce realized category spending to zero.
  const shownTotal = filter?.realizedOnly && filter.type === 'expense'
    ? Math.max(0, absTotal)
    : filter?.netTotal ? netTotal : absTotal
  const formatTotal = (value: number) => filter?.outflowTotal
    ? formatOutflow(value, userCurrency, locale)
    : formatCurrency(value, userCurrency, locale)

  // Break the total down whenever some of it is money that has not settled,
  // whether it is pending or still only projected. Gating on pending alone
  // hid the projected line from a panel that happened to have no pending row,
  // even though the total it sits under already counted the projection.
  const hasUnsettledTotal = pendingTotal !== 0 || projectedTotal !== 0

  return (
    <>
      {/* Backdrop */}
      <div
        className={`fixed inset-0 bg-black/20 z-40 transition-opacity duration-200 ${
          filter ? 'opacity-100' : 'opacity-0 pointer-events-none'
        }`}
      />

      {/* Panel */}
      <div
        ref={panelRef}
        role="complementary"
        aria-label={filter?.title}
        tabIndex={-1}
        inert={!filter}
        aria-hidden={!filter}
        className={`fixed top-0 end-0 h-full w-full max-w-md bg-card shadow-2xl z-50 transform transition-transform duration-200 ease-out flex flex-col ${
          filter ? 'translate-x-0' : 'translate-x-full rtl:-translate-x-full'
        }`}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-border shrink-0">
          <h2 className="text-sm font-semibold text-foreground truncate pe-4">
            {filter?.title}
          </h2>
          <button
            onClick={onClose}
            className="w-8 h-8 flex items-center justify-center rounded-lg hover:bg-muted text-muted-foreground hover:text-foreground transition-colors shrink-0"
            title={t('common.close')}
          >
            <X size={16} />
          </button>
        </div>

        {isAccrual && filter?.from && (
          <div className="flex items-start gap-2 px-5 py-2.5 bg-muted/40 border-b border-border text-[11px] text-muted-foreground shrink-0">
            <Info size={12} className="mt-0.5 shrink-0" />
            <span>{t('dashboard.accrualNote')}</span>
          </div>
        )}

        {/* Transaction list */}
        <div className="flex-1 overflow-auto">
          {loadError ? (
            <div role="alert" className="p-5 text-center space-y-3">
              <p className="text-sm text-destructive">{t('dashboard.drillDownError')}</p>
              <button type="button" className="text-sm text-primary hover:underline" onClick={() => {
                void refetch()
                if (includeProjections) void refetchProjections()
              }}>{t('common.retry')}</button>
            </div>
          ) : loading ? (
            <div className="p-5 space-y-3">
              {Array.from({ length: 8 }).map((_, i) => (
                <div key={i} className="h-12 bg-muted rounded-lg animate-pulse" />
              ))}
            </div>
          ) : displayItems.length === 0 ? (
            <p className="text-muted-foreground text-sm text-center py-12">
              {t('dashboard.drillDownEmpty')}
            </p>
          ) : (
            <div className="divide-y divide-border">
              {displayItems.map((item) => {
                const quickTx = quickCategorize && canQuickCategorize(item.transaction) ? item.transaction : null
                // Opening a row mid-save would show it without the category being saved.
                const saving = !!item.transaction && savingIds.has(item.transaction.id)
                const accountLabel = item.accountId ? accountLabels.get(item.accountId) : undefined
                return (
                <div
                  key={item.key}
                  aria-busy={saving || undefined}
                  className={`flex items-center gap-3 px-5 py-3 hover:bg-muted transition-colors ${!item.isProjected && onTransactionClick ? 'cursor-pointer' : ''} ${saving ? 'opacity-60' : ''}`}
                  onClick={() => {
                    if (!item.isProjected && item.transaction && !saving) {
                      onTransactionClick?.(item.transaction, queue)
                    }
                  }}
                >
                  {/* A split row shows its category when the listed part
                      sits in one, and the split icon when it spans several. */}
                  {item.transaction && isSplitByCategory(item.transaction) && !item.categoryName ? (
                    <TransactionCategoryIcon tx={item.transaction} size="lg" />
                  ) : (
                    <CategoryIcon
                      icon={item.categoryIcon}
                      color={item.categoryColor}
                      size="lg"
                    />
                  )}
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2">
                      <p className="text-sm font-medium text-foreground truncate">{item.description}</p>
                      {item.isProjected && (
                        <ProjectedTransactionBadge />
                      )}
                      {item.isPending && (
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10">
                              <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>{t('transactions.pending')}</TooltipContent>
                        </Tooltip>
                      )}
                      {item.attachmentCount > 0 && (
                        <Paperclip size={12} className="text-muted-foreground shrink-0" />
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      {new Date(item.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                      {item.categoryName && ` · ${item.categoryName}`}
                      {accountLabel && ` · ${accountLabel}`}
                      {item.partOf != null && ` · ${t('categoryLines.partOf', {
                        value: mask(formatCurrency(item.partOf, item.currency ?? userCurrency, locale)),
                      })}`}
                    </p>
                    {item.transaction && <ReportingDateBadge tx={item.transaction} locale={dateLocale} />}
                    {quickTx && quickCategorize && (
                      // Picking here must not also open the row's dialog.
                      <div
                        className="mt-1.5 max-w-[240px]"
                        onClick={(e) => e.stopPropagation()}
                        // Escape still reaches the panel; an open picker handles it first.
                        onKeyDown={(e) => { if (e.key !== 'Escape') e.stopPropagation() }}
                      >
                        <CategorySelect
                          value=""
                          onChange={(categoryId) => handleQuickCategorize(quickTx, categoryId)}
                          categories={quickCategorize.categories}
                          groups={quickCategorize.groups}
                          placeholder={t('dashboard.drillDownQuickCategorize')}
                          disabled={saving}
                          creatable
                          className="h-7 px-2 text-xs"
                        />
                      </div>
                    )}
                  </div>
                  <div className="text-end shrink-0">
                    <span
                      className={`text-sm font-semibold tabular-nums ${
                        item.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'
                      }`}
                    >
                      <span dir="ltr">
                        {item.type === 'credit' ? '+' : '-'}
                        {mask(formatCurrency(Math.abs(item.amount), item.currency ?? userCurrency, locale))}
                      </span>
                    </span>
                    {item.currency !== userCurrency && item.amountPrimary != null && (
                      <div className="flex items-center justify-end gap-1">
                        {item.transaction?.fx_fallback && (
                          <span title={t('transactions.fxFallbackTooltip')}><AlertTriangle size={11} className="text-amber-500 shrink-0" /></span>
                        )}
                        <span className="text-[10px] text-muted-foreground tabular-nums">
                          {mask(formatCurrency(Math.abs(item.amountPrimary), userCurrency, locale))}
                        </span>
                      </div>
                    )}
                  </div>
                  {onTransactionClick && item.transaction && !item.isProjected && (
                    // Makes the row's dialog discoverable next to the picker.
                    <button
                      type="button"
                      aria-label={t('dashboard.drillDownOpenTransaction')}
                      title={t('dashboard.drillDownOpenTransaction')}
                      disabled={saving}
                      className="-me-2 w-7 h-7 shrink-0 flex items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-background transition-colors disabled:pointer-events-none"
                      onClick={(e) => {
                        e.stopPropagation()
                        onTransactionClick(item.transaction!, queue)
                      }}
                    >
                      <ChevronRight size={16} className="rtl-mirror" aria-hidden="true" />
                    </button>
                  )}
                </div>
                )
              })}
            </div>
          )}
        </div>

        {/* Footer */}
        {!loadError && !loading && displayItems.length > 0 && (
          <div className="px-5 py-3 border-t border-border bg-muted/50 shrink-0">
            {hasUnsettledTotal ? (
              <div className="space-y-1">
                <div className="flex items-center justify-between gap-4 text-xs text-muted-foreground">
                  <span>{t('dashboard.drillDownSettledTotal')}</span>
                  <span className="tabular-nums text-foreground">{mask(formatTotal(postedTotal))}</span>
                </div>
                <div className="flex items-center justify-between gap-4 text-xs text-muted-foreground">
                  <span>{t('dashboard.drillDownPendingTotal')}</span>
                  <span className="tabular-nums text-foreground">{mask(formatTotal(pendingTotal))}</span>
                </div>
                {projectedTotal !== 0 && (
                  <div className="flex items-center justify-between gap-4 text-xs text-muted-foreground">
                    <span>{t('transactions.projected')}</span>
                    <span className="tabular-nums text-foreground">{mask(formatTotal(projectedTotal))}</span>
                  </div>
                )}
                <div className="flex items-center justify-between gap-4 border-t border-border pt-2 mt-2">
                  <span className="text-xs font-medium text-muted-foreground">{t('dashboard.drillDownShownTotal')}</span>
                  <span className="text-sm font-bold tabular-nums text-foreground">{mask(formatTotal(shownTotal))}</span>
                </div>
              </div>
            ) : (
              <div className="flex items-center justify-between">
                <span className="text-xs text-muted-foreground">
                  {t('dashboard.drillDownTotal', {
                    count: displayItems.length,
                    total: mask(formatTotal(shownTotal)),
                  })}
                </span>
                <span className="text-sm font-bold tabular-nums text-foreground">
                  {mask(formatTotal(shownTotal))}
                </span>
              </div>
            )}
          </div>
        )}
      </div>
    </>
  )
}
