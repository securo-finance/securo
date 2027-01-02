import { useLayoutEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { ArrowRight, Flag, MoreHorizontal, RefreshCw, SendHorizontal, Sparkles } from 'lucide-react'

import { accounts as accountsApi, budgets, dashboard, invoiceSchedules, invoices as invoicesApi, recurring as recurringApi, transactions as transactionsApi } from '@/lib/api'
import { flagState } from '@/lib/transaction-flag'
import { AGING_BUCKETS, displayNumber } from '@/lib/invoice-utils'
import { getAccountLabel, includedInRollups } from '@/lib/account-utils'
import { dueDateToPay } from '@/lib/card-bill-status'
import { formatCurrency } from '@/lib/format'
import { foldIntoSlots, rowsThatFit } from '@/lib/breakdown-rows'
import { shiftMonth } from '@/lib/month-utils'
import { daysBetween } from '@/lib/financial-month'
import { useFinancialMonth } from '@/hooks/use-financial-month'
import { useDisplayLocale, useDateLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useAssistant } from '@/contexts/assistant-context'
import { useHasModule, useWorkspace } from '@/contexts/workspace-context'
import { readHidden, storageKey } from '@/lib/card-recurring-hidden'
import { AccountIcon } from '@/components/account-icon'
import { CategoryIcon } from '@/components/category-icon'
import { Skeleton } from '@/components/ui/skeleton'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { ReportView } from '@/components/reports/ReportView'
import { usePluginView } from '@/hooks/use-plugin-view'
import { extractApiError } from '@/lib/api-errors'
import type { PluginWidgetEntry } from '@/lib/library'
import { localized } from '@/lib/localized-text'
import { pluginWidgetWindow } from '@/lib/plugin-report-view'
import type { DashboardSummary, InvoiceDirection, Transaction } from '@/types'

/**
 * What the dashboard is looking at, for widgets that fetch their own data.
 * They read through the same query keys as the dashboard, so what's already
 * loaded is shared, and they only load anything while they're on it.
 */
export interface DashboardScope {
  /** The month on screen, `YYYY-MM`. */
  month: string
  activeAccountIds: string[] | null
  activeWalletIds: string[] | null
  /** The collection holds only wallets: nothing account-based to show. */
  noAccounts: boolean
  /** The currency amounts are converted to. */
  currency: string
}

function WidgetCard({ title, action, children, className }: { title: string; action?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <div className={cn('@container flex flex-col rounded-xl border border-border bg-card shadow-sm', className)}>
      <div className="flex items-center justify-between gap-3 border-b border-border px-5 py-4">
        <p className="truncate text-sm font-semibold text-foreground">{title}</p>
        {action}
      </div>
      <div className="flex flex-1 flex-col p-5">{children}</div>
    </div>
  )
}

function CardLink({ to, label }: { to: string; label: string }) {
  return (
    <Link to={to} className="shrink-0 text-xs font-medium text-primary hover:underline">
      {label} <span aria-hidden="true" className="rtl-mirror">&rarr;</span>
    </Link>
  )
}

function Empty({ children }: { children: ReactNode }) {
  return <p className="flex flex-1 items-center justify-center py-6 text-center text-sm text-muted-foreground">{children}</p>
}

/** A load that failed: said so, with a retry, never shown as an empty result. */
export function Failed({ onRetry, message }: { onRetry: () => void; message?: string }) {
  const { t } = useTranslation()
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-2 py-6 text-center">
      <p className="text-sm text-muted-foreground">{message ?? t('widgets.loadFailed')}</p>
      <Button variant="outline" size="sm" onClick={onRetry}>
        <RefreshCw size={14} className="me-1" />
        {t('common.retry')}
      </Button>
    </div>
  )
}

function useSummary(scope: DashboardScope, month = scope.month) {
  const accountIds = scope.activeAccountIds ?? undefined
  const walletIds = scope.activeWalletIds ?? undefined
  return useQuery<DashboardSummary>({
    queryKey: ['dashboard', 'summary', month, scope.activeAccountIds, scope.activeWalletIds],
    queryFn: () => dashboard.summary(`${month}-01`, undefined, accountIds, walletIds),
    enabled: !scope.noAccounts || !!walletIds?.length,
  })
}

const expensesOf = (summary?: DashboardSummary) => Number(summary?.monthly_expenses_primary ?? summary?.monthly_expenses ?? 0)
const incomeOf = (summary?: DashboardSummary) => Number(summary?.monthly_income_primary ?? summary?.monthly_income ?? 0)

/** This month's spending against the sum of its budgets, and how much a day is left. */
export function SpendingPaceWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const hasModule = useHasModule()
  const { data: summary, isLoading, isError, refetch } = useSummary(scope)
  const { data: comparison, isLoading: budgetsLoading, isError: budgetsError, refetch: refetchBudgets } = useQuery({
    queryKey: ['budgets', 'comparison', scope.month],
    queryFn: () => budgets.comparison(`${scope.month}-01`),
    enabled: hasModule('budgets'),
  })
  const money = (value: number) => mask(formatCurrency(value, scope.currency, locale))
  const spent = expensesOf(summary)
  const budget = (comparison ?? []).reduce((sum, row) => sum + Number(row.budget_amount ?? 0), 0)

  // Days of the financial month, and how many of them have passed.
  const financialMonth = useFinancialMonth()
  const { from, to } = financialMonth.range(scope.month)
  const lastDay = daysBetween(from, to) + 1
  const isCurrent = scope.month === financialMonth.currentKey
  const today = isCurrent
    ? daysBetween(from, financialMonth.today) + 1
    : scope.month < financialMonth.currentKey ? lastDay : 0
  const used = budget > 0 ? (spent / budget) * 100 : 0
  // Where spending would be today if it went evenly through the month.
  const pace = (today / lastDay) * 100
  const left = budget - spent
  const daysLeft = lastDay - today + 1

  return (
    <WidgetCard title={t('widgets.spendingPace.title')} action={<CardLink to="/budgets" label={t('widgets.budgets')} />}>
      {isLoading || budgetsLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError || budgetsError ? (
        <Failed onRetry={() => { if (isError) void refetch(); void refetchBudgets() }} />
      ) : budget <= 0 ? (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <p className="text-2xl font-bold tabular-nums">{money(spent)}</p>
          <p className="text-xs text-muted-foreground">{t('widgets.spendingPace.noBudget')}</p>
        </div>
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <p className="flex flex-wrap items-baseline gap-x-1.5">
            <span className="text-2xl font-bold tabular-nums">{money(spent)}</span>
            <span className="text-sm text-muted-foreground tabular-nums">/ {money(budget)}</span>
          </p>
          <div>
            <div className="relative h-2 overflow-hidden rounded-full bg-muted">
              <div
                className={cn('h-full rounded-full', used > 100 ? 'bg-rose-500' : used > pace ? 'bg-amber-400' : 'bg-emerald-500')}
                style={{ width: `${Math.min(used, 100)}%` }}
              />
              {isCurrent && (
                <span aria-hidden className="absolute top-0 h-full w-0.5 bg-foreground/50" style={{ left: `${pace}%` }} />
              )}
            </div>
            <p className="mt-1.5 text-[11px] text-muted-foreground tabular-nums">
              {t('widgets.spendingPace.used', { percent: Math.round(used) })}
              {isCurrent && ` · ${t('widgets.spendingPace.paceMark')}`}
            </p>
          </div>
          <p className="text-xs text-muted-foreground">
            {left < 0
              ? t('widgets.spendingPace.over', { amount: money(-left) })
              : isCurrent
                ? t('widgets.spendingPace.perDay', { amount: money(left / daysLeft) })
                : t('widgets.spendingPace.left', { amount: money(left) })}
          </p>
        </div>
      )}
    </WidgetCard>
  )
}

/**
 * One row of the spending breakdown, and the gap between two rows, in rem: the
 * text in them is, so a larger browser font makes the rows taller with it.
 */
const BREAKDOWN_ROW_REM = 2.5
const BREAKDOWN_GAP_REM = 0.75
/** Before it is measured, and when it is alone in its row: as many rows as the ring's list had. */
const BREAKDOWN_DEFAULT_ROWS = 5

/**
 * Where the month's money went: the categories that took the most, ranked, each
 * with a bar, its share and its amount. As many rows as the widget's height
 * holds (the tallest widget in its row sets it), the rest folded into "Other".
 */
export function SpendingDistributionWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const accountIds = scope.activeAccountIds ?? undefined
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['dashboard', 'spending', scope.month, scope.activeAccountIds],
    queryFn: () => dashboard.spendingByCategory(`${scope.month}-01`, accountIds),
    enabled: !scope.noAccounts,
  })
  // The all-in amount, settled plus pending and recurring projections, as the
  // spending-by-category widget shows it. The uncategorized bucket (no
  // category id) is named in the reader's language, not the API's.
  const rows = useMemo(
    () =>
      (data ?? [])
        .map((row) => ({
          ...row,
          category_name: row.category_id ? row.category_name : t('dashboard.uncategorized'),
          total: Number(row.projected_total ?? row.total),
        }))
        .filter((row) => row.total > 0)
        .sort((a, b) => b.total - a.total),
    [data, t],
  )
  const total = rows.reduce((sum, row) => sum + row.total, 0)
  const listRef = useRef<HTMLDivElement>(null)
  const [slots, setSlots] = useState(BREAKDOWN_DEFAULT_ROWS)
  const hasRows = !isLoading && !isError && total > 0
  useLayoutEffect(() => {
    const el = listRef.current
    if (!el) return
    const measure = (height: number) => {
      // rem in pixels, read when measuring: the browser's font size can change.
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16
      // Zero until laid out (and always in jsdom): keep the default.
      if (height > 0) setSlots(rowsThatFit(height, { rowHeight: BREAKDOWN_ROW_REM * rem, gap: BREAKDOWN_GAP_REM * rem, min: 3, max: 10 }))
    }
    measure(el.getBoundingClientRect().height)
    const observer = new ResizeObserver((entries) => measure(entries[0].contentRect.height))
    observer.observe(el)
    return () => observer.disconnect()
  }, [hasRows])
  const { shown, rest } = foldIntoSlots(rows, slots)
  const largest = Math.max(shown[0]?.total ?? 0, rest)
  const money = (value: number) => mask(formatCurrency(value, scope.currency, locale))
  // A share tells as much as an amount, so it is hidden the same way.
  const share = (value: number) => mask(`${Math.round((value / total) * 100)}%`)

  return (
    <WidgetCard title={t('widgets.distribution.title')}>
      {isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : total <= 0 ? (
        <Empty>{t('dashboard.noData')}</Empty>
      ) : (
        <div className="flex flex-1 flex-col gap-4">
          <div>
            <p className="text-xs text-muted-foreground">{t('widgets.distribution.total')}</p>
            <p className="text-2xl font-bold tabular-nums">{money(total)}</p>
          </div>
          {/* The list takes what height the row leaves it, but asks only for the
              default rows: a taller neighbour makes room for more, never ours
              for fewer. The rows sit in an overlay so they never push it taller. */}
          <div
            ref={listRef}
            className="relative flex-1"
            style={{ minHeight: `${BREAKDOWN_DEFAULT_ROWS * BREAKDOWN_ROW_REM + (BREAKDOWN_DEFAULT_ROWS - 1) * BREAKDOWN_GAP_REM}rem` }}
          >
            <ul className="absolute inset-0 flex flex-col overflow-hidden" style={{ gap: `${BREAKDOWN_GAP_REM}rem` }}>
              {shown.map((row) => (
                <BreakdownRow
                  key={row.category_id ?? row.category_name}
                  icon={<CategoryIcon icon={row.category_icon} color={row.category_color} size="sm" />}
                  name={row.category_name}
                  share={share(row.total)}
                  amount={money(row.total)}
                  width={(row.total / largest) * 100}
                  color={row.category_color || 'var(--chart-muted)'}
                />
              ))}
              {rest > 0 && (
                <BreakdownRow
                  icon={
                    <span className="flex size-6 items-center justify-center rounded-md bg-muted text-muted-foreground">
                      <MoreHorizontal size={14} />
                    </span>
                  }
                  name={t('widgets.distribution.other')}
                  share={share(rest)}
                  amount={money(rest)}
                  width={(rest / largest) * 100}
                  color="var(--chart-muted)"
                />
              )}
            </ul>
          </div>
        </div>
      )}
    </WidgetCard>
  )
}

function BreakdownRow({ icon, name, share, amount, width, color }: {
  icon: ReactNode
  name: string
  share: string
  amount: string
  /** The bar's length, as a percent of the largest row's. */
  width: number
  color: string
}) {
  return (
    <li className="flex shrink-0 items-center gap-3" style={{ height: `${BREAKDOWN_ROW_REM}rem` }}>
      <span aria-hidden className="shrink-0">{icon}</span>
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline gap-2">
          <span className="min-w-0 flex-1 truncate text-sm">{name}</span>
          <span className="shrink-0 text-[11px] font-semibold tabular-nums text-muted-foreground">{share}</span>
          <span className="w-24 shrink-0 text-end text-sm font-semibold tabular-nums">{amount}</span>
        </div>
        <div aria-hidden className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-muted">
          {/* The exact length, and 2px at least so a sliver stays visible. */}
          <div className="h-full min-w-0.5 rounded-full" style={{ width: `${width}%`, backgroundColor: color }} />
        </div>
      </div>
    </li>
  )
}

/** The month so far: what came in, what went out, and the result against last month. */
export function MonthResultWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { data: summary, isLoading, isError, refetch } = useSummary(scope)
  const { data: previous } = useSummary(scope, shiftMonth(scope.month, -1))
  const income = incomeOf(summary)
  const expenses = expensesOf(summary)
  const result = income - expenses
  const before = previous ? incomeOf(previous) - expensesOf(previous) : null
  const money = (value: number) => mask(formatCurrency(value, scope.currency, locale))

  return (
    <WidgetCard title={t('widgets.monthResult.title')}>
      {isLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <div>
            <p className={cn('text-2xl font-bold tabular-nums', result < 0 ? 'text-rose-500' : 'text-foreground')}>
              <span dir="ltr">
                {result > 0 ? '+' : ''}
                {money(result)}
              </span>
            </p>
            {before !== null && (
              <p className="mt-1 text-xs text-muted-foreground tabular-nums">{t('widgets.monthResult.previous', { amount: money(before) })}</p>
            )}
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <p className="text-xs text-muted-foreground">{t('dashboard.monthlyIncome')}</p>
              <p className="text-sm font-semibold tabular-nums text-emerald-600 dark:text-emerald-400"><span dir="ltr">+{money(income)}</span></p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">{t('dashboard.monthlyExpenses')}</p>
              <p className="text-sm font-semibold tabular-nums text-rose-500"><span dir="ltr">-{money(expenses)}</span></p>
            </div>
          </div>
        </div>
      )}
    </WidgetCard>
  )
}

const UPCOMING_DAYS = 30

/** Recurring transactions due in the next 30 days. */
export function UpcomingWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const today = new Date()
  const iso = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
  const from = iso(today)
  const to = iso(new Date(today.getFullYear(), today.getMonth(), today.getDate() + UPCOMING_DAYS))
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['dashboard', 'projected-transactions', 'upcoming', from],
    queryFn: () => dashboard.projectedTransactions({ from, to }),
  })
  // Within the active collection: a recurring transaction counts when its account is in it.
  const scoped = scope.activeAccountIds
    ? (data ?? []).filter((row) => row.account_id !== null && scope.activeAccountIds!.includes(row.account_id))
    : (data ?? [])
  const rows = [...scoped].sort((a, b) => a.date.localeCompare(b.date)).slice(0, 5)

  return (
    <WidgetCard title={t('widgets.upcoming.title')} action={<CardLink to="/recurring" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-32 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : rows.length === 0 ? (
        <Empty>{t('widgets.upcoming.none', { days: UPCOMING_DAYS })}</Empty>
      ) : (
        <ul className="divide-y divide-border">
          {rows.map((row) => {
            const amount = Number(row.amount_primary ?? row.amount)
            const currency = row.amount_primary != null ? scope.currency : row.currency
            return (
              <li key={`${row.recurring_id}-${row.date}`} className="flex items-center gap-3 py-2.5 first:pt-0 last:pb-0">
                <CategoryIcon icon={row.category_icon} color={row.category_color} size="sm" />
                <span className="min-w-0 flex-1 truncate text-sm">{row.description}</span>
                <span className={cn('text-sm font-semibold tabular-nums', row.type === 'credit' ? 'text-emerald-600 dark:text-emerald-400' : 'text-foreground')}>
                  <span dir="ltr">
                    {row.type === 'credit' ? '+' : '-'}
                    {mask(formatCurrency(Math.abs(amount), currency, locale))}
                  </span>
                </span>
                <span className="w-14 text-end text-xs tabular-nums text-muted-foreground">
                  {new Date(`${row.date}T00:00:00`).toLocaleDateString(dateLocale, { day: '2-digit', month: 'short' })}
                </span>
              </li>
            )
          })}
        </ul>
      )}
    </WidgetCard>
  )
}

const FLAGGED_ROWS = 5

/**
 * Transactions flagged to come back to, the ones past their reminder date
 * first, then by date, then those without one.
 */
export function FlaggedWidget({ scope, onOpen }: { scope: DashboardScope; onOpen: (tx: Transaction) => void }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const accountIds = scope.activeAccountIds ?? undefined
  // Under 'transactions' so flagging or unflagging anywhere refreshes it.
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['transactions', 'flagged-widget', scope.activeAccountIds],
    queryFn: () => transactionsApi.list({
      flagged: true,
      account_ids: accountIds,
      sort_by: 'flag_due_date',
      sort_dir: 'asc',
      limit: FLAGGED_ROWS,
    }),
    enabled: !scope.noAccounts,
  })
  const { data: summary } = useQuery({
    queryKey: ['transactions', 'flagged-summary'],
    queryFn: () => transactionsApi.flaggedSummary(),
  })
  const rows = scope.noAccounts ? [] : (data?.items ?? [])
  const total = data?.total ?? 0
  const counts = [
    summary?.overdue ? { key: 'overdue', text: t('widgets.flagged.overdue', { count: summary.overdue }), className: 'bg-rose-500/10 text-rose-600 dark:text-rose-400' } : null,
    summary?.due_soon ? { key: 'soon', text: t('widgets.flagged.dueSoon', { count: summary.due_soon }), className: 'bg-amber-500/10 text-amber-700 dark:text-amber-400' } : null,
  ].filter((c): c is { key: string; text: string; className: string } => c !== null)
  const viewAllTo = summary?.overdue ? '/transactions?flagged=overdue' : '/transactions?flagged=1'

  return (
    <WidgetCard title={t('widgets.flagged.title')} action={<CardLink to={viewAllTo} label={t('widgets.viewAll')} />}>
      {isLoading && !scope.noAccounts ? (
        <Skeleton className="h-32 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : rows.length === 0 ? (
        <Empty>{t('widgets.flagged.none')}</Empty>
      ) : (
        <div className="flex flex-col gap-3">
          {counts.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {counts.map((c) => (
                <span key={c.key} className={cn('rounded-full px-2 py-0.5 text-[11px] font-semibold', c.className)}>{c.text}</span>
              ))}
            </div>
          )}
          <ul className="divide-y divide-border">
            {rows.map((tx) => {
              const state = flagState(tx)
              const amount = Number(tx.amount_primary ?? tx.amount)
              const currency = tx.amount_primary != null ? scope.currency : tx.currency
              return (
                <li key={tx.id}>
                  <button
                    type="button"
                    onClick={() => onOpen(tx)}
                    className="flex w-full items-center gap-3 py-2.5 text-start hover:text-primary"
                  >
                    <Flag
                      size={14}
                      className={cn('shrink-0 fill-current', state === 'overdue' ? 'text-rose-600 dark:text-rose-400' : 'text-amber-600 dark:text-amber-400')}
                      aria-hidden="true"
                    />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm">{tx.description}</span>
                      {tx.flag_note && <span className="block truncate text-xs text-muted-foreground">{tx.flag_note}</span>}
                    </span>
                    <span className={cn('text-sm font-semibold tabular-nums', tx.type === 'credit' ? 'text-emerald-600 dark:text-emerald-400' : 'text-foreground')}>
                      <span dir="ltr">
                        {tx.type === 'credit' ? '+' : '-'}
                        {mask(formatCurrency(Math.abs(amount), currency, locale))}
                      </span>
                    </span>
                    <span className={cn('w-16 text-end text-xs tabular-nums', state === 'overdue' ? 'font-medium text-rose-600 dark:text-rose-400' : 'text-muted-foreground')}>
                      {tx.flag_due_date
                        ? new Date(`${tx.flag_due_date}T00:00:00`).toLocaleDateString(dateLocale, { day: '2-digit', month: 'short' })
                        : t('widgets.flagged.noDate')}
                    </span>
                  </button>
                </li>
              )
            })}
          </ul>
          {total > rows.length && (
            <p className="text-xs text-muted-foreground">{t('widgets.flagged.more', { count: total - rows.length })}</p>
          )}
        </div>
      )}
    </WidgetCard>
  )
}

/** What the open credit cards ask for on their next due dates, and the
 * balance left once that is paid (issue #2519). A connected card's balance is
 * its used limit, which also counts installments due on later bills, so the
 * balance is the secondary figure; the main one is the card's open bill, as
 * its page shows. */
export function CreditCardsWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { data: list, isLoading, isError, refetch } = useQuery({ queryKey: ['accounts'], queryFn: () => accountsApi.list() })
  const open = (list ?? []).filter((a) => !a.is_closed)
  const { activeAccountIds } = scope
  const scoped = activeAccountIds === null ? includedInRollups(open)
    : open.filter((a) => activeAccountIds.includes(a.id))
  const cards = scoped.filter((a) => a.type === 'credit_card')
  const available = scoped
    .filter((a) => a.type === 'checking' || a.type === 'savings')
    .reduce((sum, a) => sum + Number(a.balance_primary ?? a.current_balance), 0)
  const money = (value: number, currency = scope.currency) => mask(formatCurrency(value, currency, locale))
  const owedBalance = (card: (typeof cards)[number]) => Math.max(0, -Number(card.balance_primary ?? card.current_balance))
  const openBill = (card: (typeof cards)[number]) =>
    card.open_bill_total == null ? null : Math.max(0, Number(card.open_bill_total_primary ?? card.open_bill_total))
  // Cards on one shared credit line report the line's whole balance each: list
  // the line once, under all its cards' names, with the line's balance once
  // and each card's own bill added up. The line is due on the earliest of its
  // cards' due dates.
  const lineBill = (card: (typeof cards)[number]) =>
    card.line_open_bill_total == null ? null : Math.max(0, Number(card.line_open_bill_total_primary ?? card.line_open_bill_total))
  type Line = { card: (typeof cards)[number]; label: string; bills: (number | null)[]; balance: number; due: string | null }
  const lines = new Map<string, Line>()
  for (const card of cards) {
    const due = dueDateToPay(card)
    const key = card.shared_balance_group ?? card.id
    const existing = lines.get(key)
    if (existing) {
      existing.label = `${existing.label} · ${getAccountLabel(card)}`
      existing.bills.push(openBill(card))
      if (due && (!existing.due || due < existing.due)) existing.due = due
      continue
    }
    lines.set(key, { card, label: getAccountLabel(card), bills: [openBill(card)], balance: owedBalance(card), due })
  }
  // Without a known bill (a card with no cycle days), the balance stands in.
  // A shared line's cards report each bill's face value, paid or not (the
  // line's payment lands on one of them), so the line owes what the API
  // settles for the whole line, never more than its balance; the balance
  // stands in while that is unknown.
  const rows = [...lines.values()].map((line) => {
    if (line.card.shared_balance_group) {
      const settled = lineBill(line.card)
      return { ...line, owes: settled == null ? line.balance : Math.min(settled, line.balance) }
    }
    const known = line.bills.filter((bill): bill is number => bill != null)
    return { ...line, owes: known.length > 0 ? known.reduce((sum, bill) => sum + bill, 0) : line.balance }
  })
  const owed = rows.reduce((sum, row) => sum + row.owes, 0)
  const shown = rows
    .filter((row) => row.owes > 0 || row.balance > 0)
    .sort((a, b) => b.owes - a.owes || b.balance - a.balance)
    .slice(0, 4)

  return (
    <WidgetCard title={t('widgets.cards.title')} action={<CardLink to="/accounts" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-28 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : cards.length === 0 ? (
        <Empty>{t('widgets.cards.none')}</Empty>
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <div>
            <p className="text-2xl font-bold tabular-nums">{money(owed)}</p>
            <p className="mt-1 text-xs text-muted-foreground tabular-nums">
              {t('widgets.cards.afterPaying', { amount: money(available - owed) })}
            </p>
          </div>
          {shown.length > 0 && (
            <ul className="space-y-2">
              {shown.map(({ card, label, owes, balance, due }) => (
                <li key={card.id} className="flex items-center gap-2.5">
                  <AccountIcon account={card} size="xs" className="h-5 w-5 rounded-md" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm" title={label}>{label}</span>
                    {Math.abs(balance - owes) > 0.005 && (
                      <span className="block truncate text-xs tabular-nums text-muted-foreground">
                        {t('widgets.cards.balance', { amount: money(balance) })}
                      </span>
                    )}
                  </span>
                  <span className="text-sm font-semibold tabular-nums">{money(owes)}</span>
                  {due && (
                    <span className="w-14 text-end text-xs tabular-nums text-muted-foreground">
                      {new Date(`${due}T00:00:00`).toLocaleDateString(dateLocale, { day: '2-digit', month: 'short' })}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </WidgetCard>
  )
}

/** A question for the agent, straight from the dashboard; the answer opens in the chat. */
export function AssistantWidget() {
  const { t } = useTranslation()
  const { available, ask } = useAssistant()
  const [message, setMessage] = useState('')
  const suggestions = [t('widgets.assistant.suggestion1'), t('widgets.assistant.suggestion2'), t('widgets.assistant.suggestion3')]

  const submit = (event: FormEvent) => {
    event.preventDefault()
    const text = message.trim()
    if (!text) return
    ask(text)
    setMessage('')
  }

  return (
    <WidgetCard title={t('widgets.assistant.title')}>
      {!available ? (
        <Empty>{t('widgets.assistant.unavailable')}</Empty>
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <div className="flex items-start gap-3">
            <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <Sparkles size={18} />
            </span>
            <p className="text-sm text-muted-foreground">{t('widgets.assistant.hint')}</p>
          </div>
          <div className="flex flex-wrap gap-2">
            {suggestions.map((suggestion) => (
              <button
                key={suggestion}
                type="button"
                onClick={() => ask(suggestion)}
                className="inline-flex items-center gap-1 rounded-full border border-border bg-background px-3 py-1 text-xs text-muted-foreground transition-colors hover:border-foreground/25 hover:text-foreground"
              >
                {suggestion}
                <ArrowRight size={12} />
              </button>
            ))}
          </div>
          <form onSubmit={submit} className="flex items-center gap-2 rounded-lg border border-border bg-background p-1 ps-3 focus-within:ring-2 focus-within:ring-ring/30">
            <input
              value={message}
              onChange={(event) => setMessage(event.target.value)}
              placeholder={t('widgets.assistant.placeholder')}
              aria-label={t('widgets.assistant.placeholder')}
              className="min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
            />
            <Button type="submit" size="sm" disabled={!message.trim()} aria-label={t('widgets.assistant.send')}>
              <SendHorizontal size={14} />
            </Button>
          </form>
        </div>
      )}
    </WidgetCard>
  )
}

// ---------------------------------------------------------------------------
// Invoices: only in a workspace that shows them (see `requires` in the library)
// ---------------------------------------------------------------------------

/**
 * The invoices page's own summary, under its query key, so both read one
 * cache and what the page changes shows here. It is the whole workspace's,
 * in the reader's currency: an invoice isn't tied to an account, so the
 * collection filter doesn't narrow it.
 */
function useInvoiceSummary(direction: InvoiceDirection) {
  return useQuery({
    queryKey: ['invoice-summary', direction],
    queryFn: () => invoicesApi.summary(direction),
  })
}

/** What clients owe (or what is owed to suppliers): the total, the late part, and what came in this month. */
export function InvoiceTotalsWidget({ direction, scope }: { direction: InvoiceDirection; scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { data: summary, isLoading, isError, refetch } = useInvoiceSummary(direction)
  const money = (value: string | number | undefined) => mask(formatCurrency(Number(value ?? 0), scope.currency, locale))
  const receivable = direction === 'receivable'
  const overdue = Number(summary?.overdue_amount ?? 0)

  return (
    <WidgetCard
      title={t(receivable ? 'widgets.receivables.title' : 'widgets.payables.title')}
      action={<CardLink to="/invoices" label={t('widgets.viewAll')} />}
    >
      {isLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError || !summary ? (
        <Failed onRetry={() => void refetch()} />
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <div>
            <p className="text-xs text-muted-foreground">{t(receivable ? 'invoices.summary.outstanding' : 'invoices.summary.owed')}</p>
            <p className="text-2xl font-bold tabular-nums">{money(summary.outstanding)}</p>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <p className="text-xs text-muted-foreground">{t('invoices.summary.overdue')}</p>
              <p className={cn('text-sm font-semibold tabular-nums', overdue > 0 ? 'text-rose-500' : 'text-foreground')}>{money(overdue)}</p>
              {summary.overdue_count > 0 && (
                <p className="text-xs text-muted-foreground">{t('invoices.summary.overdueCount', { count: summary.overdue_count })}</p>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">
                {t(receivable ? 'invoices.summary.receivedThisMonth' : 'invoices.summary.paidThisMonth')}
              </p>
              <p className={cn('text-sm font-semibold tabular-nums', receivable && Number(summary.received_this_month) > 0 && 'text-emerald-600 dark:text-emerald-400')}>
                {money(summary.received_this_month)}
              </p>
            </div>
          </div>
        </div>
      )}
    </WidgetCard>
  )
}

/** What clients owe, by how late it is. */
export function AgingWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { data: summary, isLoading, isError, refetch } = useInvoiceSummary('receivable')
  const amountOf = (key: (typeof AGING_BUCKETS)[number]['key']) => Number(summary?.buckets[key] ?? 0)
  const total = AGING_BUCKETS.reduce((sum, bucket) => sum + amountOf(bucket.key), 0)

  return (
    <WidgetCard title={t('widgets.aging.title')} action={<CardLink to="/invoices" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : total <= 0 ? (
        <Empty>{t('invoices.summary.nothingDue')}</Empty>
      ) : (
        <div className="flex flex-1 flex-col gap-4">
          <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-muted" role="img" aria-label={t('widgets.aging.title')}>
            {AGING_BUCKETS.map((bucket) =>
              amountOf(bucket.key) > 0 ? (
                <div key={bucket.key} className={bucket.tone} style={{ width: `${(amountOf(bucket.key) / total) * 100}%` }} />
              ) : null,
            )}
          </div>
          <dl className="space-y-1.5">
            {AGING_BUCKETS.map((bucket) =>
              amountOf(bucket.key) > 0 ? (
                <div key={bucket.key} className="flex items-center gap-2 text-sm">
                  <span className={cn('size-2 shrink-0 rounded-full', bucket.tone)} />
                  <dt className="text-muted-foreground">{t(`invoices.bucket.${bucket.key}`)}</dt>
                  <dd className="ms-auto font-medium tabular-nums">{mask(formatCurrency(amountOf(bucket.key), scope.currency, locale))}</dd>
                </div>
              ) : null,
            )}
          </dl>
        </div>
      )}
    </WidgetCard>
  )
}

/** The next invoices clients have to pay, soonest first. */
export function InvoicesDueWidget() {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { data: summary, isLoading, isError, refetch } = useInvoiceSummary('receivable')
  const rows = summary?.upcoming ?? []

  return (
    <WidgetCard title={t('widgets.invoicesDue.title')} action={<CardLink to="/invoices" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-32 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : rows.length === 0 ? (
        <Empty>{t('widgets.invoicesDue.none')}</Empty>
      ) : (
        <ul className="divide-y divide-border">
          {rows.map((invoice) => {
            const number = displayNumber(invoice)
            return (
              <li key={invoice.id}>
                <Link to={`/invoices/${invoice.id}`} className="flex items-center gap-3 py-2.5 hover:text-primary">
                  <span className="min-w-0 flex-1 truncate text-sm">
                    {invoice.payee?.name ?? t('widgets.invoicesDue.noClient')}
                    {number && <span className="ms-1.5 text-xs text-muted-foreground">#{number}</span>}
                  </span>
                  <span className="text-sm font-semibold tabular-nums">{mask(formatCurrency(Number(invoice.balance), invoice.currency, locale))}</span>
                  <span className="w-14 text-end text-xs tabular-nums text-muted-foreground">
                    {/* An invoice in installments is due on its next unpaid one. */}
                    {new Date(`${invoice.next_due_date ?? invoice.due_date}T00:00:00`).toLocaleDateString(dateLocale, { day: '2-digit', month: 'short' })}
                  </span>
                </Link>
              </li>
            )
          })}
        </ul>
      )}
    </WidgetCard>
  )
}

/** What recurring invoices bring in a month, per currency, and what was lost lately. */
export function RecurringRevenueWidget({ scope }: { scope: DashboardScope }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { data: summary, isLoading, isError, refetch } = useQuery({
    queryKey: ['invoice-schedule-summary'],
    queryFn: invoiceSchedules.summary,
  })
  // The reader's currency first; agreements in others follow.
  const rows = [...(summary?.by_currency ?? [])]
    .filter((row) => row.active_count > 0 || Number(row.monthly_lost) > 0)
    .sort((a, b) => Number(b.currency === scope.currency) - Number(a.currency === scope.currency))
  const [main, ...others] = rows
  const pastDue = rows.reduce((sum, row) => sum + row.past_due_count, 0)
  const money = (value: string, currency: string) => mask(formatCurrency(Number(value), currency, locale))

  return (
    <WidgetCard title={t('widgets.recurringRevenue.title')} action={<CardLink to="/invoices/schedules" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : !main ? (
        <Empty>{t('invoices.schedules.summary.none')}</Empty>
      ) : (
        <div className="flex flex-1 flex-col justify-between gap-4">
          <div>
            <p className="text-xs text-muted-foreground">{t('invoices.schedules.summary.monthly')}</p>
            <p className="text-2xl font-bold tabular-nums">{money(main.monthly_recurring, main.currency)}</p>
            {others.map((row) => (
              <p key={row.currency} className="text-sm font-semibold tabular-nums text-muted-foreground">
                + {money(row.monthly_recurring, row.currency)}
              </p>
            ))}
            <p className="mt-1 text-xs text-muted-foreground">
              {t('invoices.schedules.summary.activeCount', { count: rows.reduce((sum, row) => sum + row.active_count, 0) })}
            </p>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <p className="text-xs text-muted-foreground">{t('invoices.schedules.summary.lost')}</p>
              {rows
                .filter((row) => row === main || Number(row.monthly_lost) > 0)
                .map((row) => (
                  <p key={row.currency} className={cn('text-sm font-semibold tabular-nums', Number(row.monthly_lost) > 0 ? 'text-rose-500' : 'text-foreground')}>
                    {money(row.monthly_lost, row.currency)}
                  </p>
                ))}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">{t('invoices.schedules.summary.pastDue')}</p>
              <p className={cn('text-sm font-semibold tabular-nums', pastDue > 0 ? 'text-rose-500' : 'text-foreground')}>
                {pastDue}
              </p>
            </div>
          </div>
        </div>
      )}
    </WidgetCard>
  )
}

const CARD_SUBSCRIPTION_ROWS = 5

/** Subscriptions found on card charges: what the active ones cost a month, and the biggest. */
export function CardSubscriptionsWidget() {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { current } = useWorkspace()
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['card-recurring', current?.id],
    queryFn: () => recurringApi.cardDetected(),
  })
  // What was marked "not a subscription" on the recurring page stays out here too.
  const hidden = readHidden(storageKey(current?.id))
  const active = (data?.items ?? [])
    .filter((item) => item.kind === 'subscription' && item.is_active && !hidden.has(item.key))
    .sort((a, b) => Number(b.monthly_cost) - Number(a.monthly_cost))
  const total = active.reduce((sum, item) => sum + Number(item.monthly_cost), 0)
  const money = (value: number | string) => mask(formatCurrency(Number(value), data?.currency ?? 'BRL', locale))

  // Said under the total, or under "none" when every subscription was in a currency left out.
  const unconverted = data && data.unconverted_currencies.length > 0 && (
    <p className="text-xs text-amber-600">
      {t('cardRecurring.unconverted', { currencies: data.unconverted_currencies.join(', ') })}
    </p>
  )

  return (
    <WidgetCard title={t('cardRecurring.subscriptions')} action={<CardLink to="/recurring" label={t('widgets.viewAll')} />}>
      {isLoading ? (
        <Skeleton className="h-24 w-full" />
      ) : isError ? (
        <Failed onRetry={() => void refetch()} />
      ) : active.length === 0 ? (
        <>
          <Empty>{t('cardRecurring.none')}</Empty>
          {unconverted}
        </>
      ) : (
        <div className="flex flex-1 flex-col gap-3">
          <p className="text-2xl font-bold tabular-nums">{t('cardRecurring.perMonth', { amount: money(total) })}</p>
          {unconverted}
          <ul className="space-y-1.5">
            {active.slice(0, CARD_SUBSCRIPTION_ROWS).map((item) => (
              <li key={item.key} data-testid="card-subscription-row" className="flex items-center justify-between gap-3 text-sm">
                <span className="min-w-0 truncate" title={item.merchant_names.join(' / ')}>{item.merchant_names[0] ?? item.brand}</span>
                <span className="shrink-0 tabular-nums text-muted-foreground">{money(item.monthly_cost)}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </WidgetCard>
  )
}

/**
 * A widget a plugin adds to the dashboard (ADR 0034): a query Securo adds up
 * or the plugin's own code, drawn as a report's view inside the card, for the
 * month and the accounts the dashboard shows.
 */
export function PluginWidget({ entry, scope }: { entry: PluginWidgetEntry; scope: DashboardScope }) {
  const { t, i18n } = useTranslation()
  const { report } = entry
  const financialMonth = useFinancialMonth()
  const dateLocale = useDateLocale()
  const { from, to } = pluginWidgetWindow(scope.month, report.period, financialMonth.range)
  const { data, isLoading, isError, isPlaceholderData, error, refetch, view, hasWidget, empty, periodRefused } = usePluginView(
    entry,
    'dashboard',
    scope.noAccounts || !financialMonth.ready ? undefined : from,
    to,
    scope.activeAccountIds ?? undefined,
  )
  // A query widget's months are the server's financial months. A code widget
  // names its own, which are the calendar's.
  const monthNames = financialMonth.isDefault || data?.code !== false ? undefined : {
    tick: (key: string) =>
      new Date(`${financialMonth.range(key).from}T00:00:00`).toLocaleDateString(dateLocale, { day: 'numeric', month: 'short' }),
    title: (key: string) => financialMonth.label(key, i18n.language),
  }
  const title = localized(entry.plugin.title, i18n.language)
  const period = report.period !== 'month' ? (
    <span className="shrink-0 text-xs text-muted-foreground">{t(`widgets.plugin.period.${report.period}`)}</span>
  ) : undefined

  const failed = <Failed onRetry={() => void refetch()} message={extractApiError(error, t('widgets.loadFailed'))} />
  // Above a widget the plugin draws itself (ADR 0114): whoever types into it should know first whose it is.
  const source = (
    <p className={cn('truncate text-[11px] text-muted-foreground', hasWidget ? 'mb-3' : 'mt-3')}>
      {t('library.fromPlugin', { name: localized(entry.plugin.name, i18n.language) })}
    </p>
  )

  return (
    <WidgetCard title={title} action={period}>
      {hasWidget && source}
      {scope.noAccounts ? (
        <Empty>{t('dashboard.noData')}</Empty>
      ) : isLoading || !financialMonth.ready ? (
        <Skeleton className="h-40 w-full" />
      ) : periodRefused ? (
        <Empty>{t('reports.pluginReport.periodTooLong')}</Empty>
      ) : isError && !hasWidget ? (
        failed
      ) : view && !empty ? (
        <>
          {/* What was typed into a widget is only in there, so a refresh that failed doesn't close it. */}
          {isError && failed}
          <ReportView view={view} currency={data?.currency ?? scope.currency} name={title} flat fading={isPlaceholderData} monthNames={monthNames} />
        </>
      ) : (
        <Empty>{t('dashboard.noData')}</Empty>
      )}
      {!hasWidget && source}
    </WidgetCard>
  )
}
