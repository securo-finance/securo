import { useState } from 'react'
import { useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { AlertCircle, Check, ChevronDown, ChevronRight, Loader2, Sparkles } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { translateApiMessage } from '@/lib/api-error-translations'
import { extractApiError } from '@/lib/api-errors'
import { cn } from '@/lib/utils'
import { formatDate } from '@/lib/date-range-format'
import { formatCurrency } from '@/lib/format'
import { invalidateCategoryQueries, invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { payeeErrorCodeMessage, payeeErrorMessage } from '@/lib/payee-error-message'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import {
  accounts,
  agents,
  assets,
  budgets,
  categories,
  categoryGroups,
  goals,
  payees,
  recurring,
  rules,
  transactions,
} from '@/lib/api'

import type { ProposalKind, ProposalData, TransferLeg } from '@/lib/agent-proposals'
import type { RoutineSchedule } from '@/lib/api'
import { describeSchedule } from '@/lib/routine-schedule'
import { ProposalChanges } from './proposal-changes'

interface Props {
  toolCallId: string
  data: ProposalData
  /** The raw payload behind a disclosure, for who builds agents; hidden
   *  where the chat is for people only (a managed instance). */
  showRaw?: boolean
}

const APPLIED_KEY = 'securo:agent-proposal-applied'

function loadApplied(): Record<string, { ts: number; ref?: string }> {
  try {
    return JSON.parse(localStorage.getItem(APPLIED_KEY) || '{}')
  } catch {
    return {}
  }
}

function persistApplied(toolCallId: string, ref?: string) {
  const all = loadApplied()
  all[toolCallId] = { ts: Date.now(), ref }
  localStorage.setItem(APPLIED_KEY, JSON.stringify(all))
}

class StaleArchiveProposalError extends Error {
  readonly missingCount: number
  readonly updatedCount: number

  constructor(missingIds: string[], updatedCount: number) {
    super('stale archive proposal')
    this.missingCount = missingIds.length
    this.updatedCount = updatedCount
  }
}

// The money views (with the holdings list and the Performance and Income tabs
// of the Assets page), plus the holdings' wallets, values, trades and charts.
function refreshHoldingViews(qc: QueryClient) {
  invalidateFinancialQueries(qc)
  for (const key of [
    'asset-groups',
    'asset-values',
    'asset-trend',
    'asset-transactions',
    'portfolio-trend',
  ]) {
    qc.invalidateQueries({ queryKey: [key] })
  }
  // Only the gaps: a proposal does not change the symbol searches or the
  // answers kept for the session under the same prefix.
  qc.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
}

export function ProposalCard({ toolCallId, data, showRaw = true }: Props) {
  const { t } = useTranslation()
  const dateLocale = useDateLocale()
  const displayLocale = useDisplayLocale()
  const qc = useQueryClient()
  const initiallyApplied = loadApplied()[toolCallId]
  const [appliedAt, setAppliedAt] = useState<number | null>(initiallyApplied?.ts ?? null)
  const [staleMessage, setStaleMessage] = useState<string | null>(null)
  const [showJson, setShowJson] = useState(false)

  const apply = useMutation({
    mutationFn: () => applyProposal(data),
    onSuccess: (ref) => {
      setStaleMessage(null)
      persistApplied(toolCallId, typeof ref === 'string' ? ref : undefined)
      setAppliedAt(Date.now())
      toast.success(t('agents.proposal.applied'))
      // Invalidate the broad surface that proposals may have changed.
      refreshHoldingViews(qc)
      invalidateCategoryQueries(qc)
      for (const key of [
        'payees',
        'recurring',
        'rules',
        'rule-packs',
        'groups',
        'transfer-candidates',
        'reimbursements',
        'reimbursement-candidates',
        'reconciliation-suggestions',
        'reconciliation-history',
        'category-suggestions',
        'agent-routines',
      ]) {
        qc.invalidateQueries({ queryKey: [key] })
      }
    },
    onError: (err: unknown) => {
      if (err instanceof StaleArchiveProposalError) {
        const msg =
          err.updatedCount > 0
            ? t('agents.proposal.staleTargetsPartial', {
                updated: err.updatedCount,
                missing: err.missingCount,
              })
            : t('agents.proposal.staleTargets', { count: err.missingCount })
        setStaleMessage(msg)
        toast.error(msg)
        if (err.updatedCount > 0) refreshHoldingViews(qc)
        return
      }
      toast.error(payeeErrorMessage(err, t) ?? extractApiError(err, t('agents.proposal.applyFailed')))
    },
  })

  // Backend already short-circuits with {error: "..."} on bad input. A null
  // conversion is one too large to store, which the save refuses; the note says so.
  const error = data.error || (data.derived?.amount_primary === null ? data.derived.note : undefined)
  if (error) {
    return (
      <div className="rounded-md border border-rose-300/50 bg-rose-50/40 dark:bg-rose-950/15 px-3 py-2 text-sm flex items-center gap-2 text-rose-700 dark:text-rose-200">
        <AlertCircle className="h-4 w-4 shrink-0" />
        <span className="min-w-0 break-words">
          {payeeErrorCodeMessage(error, t) ?? translateApiMessage(error)}
        </span>
      </div>
    )
  }

  if (!data.kind) return null

  const kind = data.kind
  const summary = renderSummary(kind, data, t, dateLocale, displayLocale)
  const isApplied = appliedAt !== null
  const isStale = !isApplied && staleMessage !== null

  return (
    <div
      className={cn(
        'rounded-md border text-sm overflow-hidden',
        isApplied
          ? 'border-emerald-300/40 bg-emerald-50/30 dark:bg-emerald-950/15'
          : isStale
            ? 'border-rose-300/50 bg-rose-50/40 dark:bg-rose-950/15'
            : 'border-amber-300/50 bg-amber-50/40 dark:bg-amber-950/15',
      )}
    >
      <div className="px-3 py-2.5 flex items-start gap-3">
        <div className="shrink-0 mt-0.5">
          {isApplied ? (
            <Check className="h-4 w-4 text-emerald-600" />
          ) : isStale ? (
            <AlertCircle className="h-4 w-4 text-rose-600" />
          ) : (
            <Sparkles className="h-4 w-4 text-amber-600" />
          )}
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="font-semibold">{kindTitle(kind, t)}</span>
            <span
              className={cn(
                'text-[10px] uppercase tracking-wider px-1.5 py-0.5 rounded',
                isApplied
                  ? 'bg-emerald-200/70 text-emerald-900 dark:bg-emerald-900/40 dark:text-emerald-200'
                  : isStale
                    ? 'bg-rose-200/70 text-rose-900 dark:bg-rose-900/40 dark:text-rose-200'
                    : 'bg-amber-200/70 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200',
              )}
            >
              {isApplied
                ? t('agents.proposal.applied')
                : isStale
                  ? t('agents.proposal.stale')
                  : t('agents.proposal.label')}
            </span>
          </div>
          <div className="mt-1 text-muted-foreground text-[13px] leading-snug">{summary}</div>
          {isStale && (
            <div className="mt-1 text-xs text-rose-700 dark:text-rose-300">{staleMessage}</div>
          )}
          <SplitPreview proposed={data.proposed} />
          <ProposalChanges data={data} />
        </div>
        <div className="shrink-0 flex items-center gap-1.5">
          {isApplied ? (
            <span className="text-xs text-emerald-700 dark:text-emerald-300 inline-flex items-center gap-1">
              <Check className="h-3.5 w-3.5" />
              {t('agents.proposal.applied')}
            </span>
          ) : isStale ? (
            <span className="text-xs text-rose-700 dark:text-rose-300 inline-flex items-center gap-1">
              <AlertCircle className="h-3.5 w-3.5" />
              {t('agents.proposal.stale')}
            </span>
          ) : (
            <Button size="sm" onClick={() => apply.mutate()} disabled={apply.isPending}>
              {apply.isPending ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin me-1.5" />
              ) : (
                <Check className="h-3.5 w-3.5 me-1.5" />
              )}
              {t('agents.proposal.apply')}
            </Button>
          )}
        </div>
      </div>
      {showRaw && (
        <button
          type="button"
          onClick={() => setShowJson((v) => !v)}
          className="w-full text-[11px] uppercase tracking-wider text-muted-foreground hover:text-foreground border-t px-3 py-1.5 flex items-center gap-1.5"
        >
          {showJson ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
          {t('agents.proposal.showRaw')}
        </button>
      )}
      {showRaw && showJson && (
        <pre className="border-t px-3 py-2 text-[11px] leading-snug font-mono bg-background/60 overflow-x-auto">
          {safeStringify(data)}
        </pre>
      )}
    </div>
  )
}

function kindTitle(kind: ProposalKind, t: ReturnType<typeof useTranslation>['t']): string {
  if (kind === 'create_rule') return t('rules.newRule')
  if (kind === 'update_rule') return t('rules.editRule')
  if (kind === 'delete_rule') return t('rules.confirmDeleteTitle')
  if (kind === 'create_manual_account') return t('accounts.addManual')
  if (kind === 'update_manual_account') return t('accounts.editAccount')
  if (kind === 'create_payee') return t('payees.add')
  if (kind === 'update_payee') return t('payees.edit')
  if (kind === 'merge_payees') return t('payees.mergeTitle')
  return t(`agents.proposal.kind.${kind}`)
}

function assetTypeLabel(
  assetType: unknown,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  const raw = String(assetType ?? 'other')
  const suffix = raw
    .replace(/_([a-z])/g, (_, c: string) => c.toUpperCase())
    .replace(/^./, (c) => c.toUpperCase())
  return t(`assets.type${suffix}`, { defaultValue: raw })
}

function formatAssetMoney(
  amount: unknown,
  currency: unknown,
  displayLocale: string,
): string {
  if (amount == null) return '?'
  const n = typeof amount === 'number' ? amount : Number(amount)
  if (!Number.isFinite(n)) return '?'
  const c = typeof currency === 'string' && currency ? currency : 'BRL'
  return formatCurrency(n, c, displayLocale)
}

function assetFieldLabel(
  field: string,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  switch (field) {
    case 'name':
      return t('assets.name')
    case 'type':
      return t('assets.type')
    case 'currency':
      return t('assets.currency')
    case 'units':
      return t('assets.quantity')
    case 'purchase_date':
      return t('assets.purchaseDate')
    case 'purchase_price':
      return t('assets.purchasePrice')
    case 'sell_date':
      return t('assets.sellDate')
    case 'sell_price':
      return t('assets.sellPrice')
    case 'growth_type':
      return t('assets.growthType')
    case 'growth_rate':
      return t('assets.growthRate')
    case 'growth_frequency':
      return t('assets.growthFrequency')
    case 'growth_start_date':
      return t('assets.growthStartDate')
    case 'group_id':
      return t('assets.wallet')
    case 'ticker':
      return t('assets.ticker')
    case 'ticker_exchange':
      return t('assets.tickerExchange')
    default:
      return field
  }
}

function formatChangeEntries(
  changes: Record<string, unknown>,
  target: Record<string, unknown>,
  changeLabels: ProposalData['change_labels'],
  t: ReturnType<typeof useTranslation>['t'],
  dateLocale: string,
  displayLocale: string,
  moneyFields: Set<string>,
  dateFields: Set<string>,
  replacedValues: number[] = [],
): string {
  const beforeCurrency = target.currency
  const afterCurrency = changes.currency ?? target.currency
  return Object.entries(changes)
    .map(([k, v]) => {
      if (k === 'value_entry') {
        const entry = v as { amount: number; date: string }
        // What that day holds, not what the holding is worth today.
        const before = replacedValues.at(-1)
        return `${t('assets.currentValue')}: ${
          before == null ? '∅' : formatAssetMoney(before, beforeCurrency, displayLocale)
        } → ${formatAssetMoney(entry.amount, afterCurrency, displayLocale)} (${formatDate(entry.date, dateLocale)})`
      }
      const fieldLabel = assetFieldLabel(k, t)
      const labelPair = changeLabels?.[k]
      if (labelPair) {
        return `${fieldLabel}: ${String(labelPair.before ?? '∅')} → ${String(labelPair.after ?? '∅')}`
      }
      const rawBefore = target[k]
      const formatVal = (val: unknown, currency: unknown) => {
        if (val == null) return '∅'
        if (moneyFields.has(k)) return formatAssetMoney(val, currency, displayLocale)
        if (dateFields.has(k)) return formatDate(String(val), dateLocale)
        return String(val)
      }
      return `${fieldLabel}: ${formatVal(rawBefore, beforeCurrency)} → ${formatVal(v, afterCurrency)}`
    })
    .join(', ')
}

function accountTypeLabel(
  accountType: unknown,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  const type = String(accountType ?? '')
  return t(`accounts.type${type.charAt(0).toUpperCase()}${type.slice(1)}`)
}

function manualAccountFieldLabel(
  field: string,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  if (field === 'name') return t('accounts.accountName')
  if (field === 'type') return t('accounts.accountType')
  if (field === 'opening_balance') return t('accounts.openingBalanceDescription')
  if (field === 'opening_balance_date') return t('accounts.balanceDate')
  return field
}

function manualAccountChangeValue(
  field: string,
  value: unknown,
  currency: unknown,
  dateLocale: string,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  if (value == null) return '∅'
  if (field === 'opening_balance') return fmt(value, currency)
  if (field === 'opening_balance_date') return formatDate(String(value), dateLocale)
  if (field === 'type') return accountTypeLabel(value, t)
  return String(value)
}

function renderSummary(
  kind: ProposalKind,
  d: ProposalData,
  t: ReturnType<typeof useTranslation>['t'],
  dateLocale: string,
  displayLocale: string,
): string {
  const p = (d.proposed || {}) as Record<string, unknown>
  const tgt = (d.target || {}) as Record<string, unknown>
  switch (kind) {
    case 'categorize':
      return t('agents.proposal.summary.categorize', {
        count: d.affected_count ?? d.affected?.length ?? 0,
        category: d.target_category?.name ?? '?',
      })
    case 'create_category':
      return t('agents.proposal.summary.createCategory', {
        name: String(p.name ?? '?'),
      }) + (p.is_income === true ? ` · ${t('categories.isIncomeBadge')}` : '')
        + (d.name_collision ? ` — ${t('agents.proposal.collision', { name: d.name_collision.name })}` : '')
    case 'create_budget':
      return t('agents.proposal.summary.createBudget', {
        category: String((p.category_name as string) ?? p.category_id ?? '?'),
        amount: fmt(p.amount, p.currency),
        month: String(p.month ?? '?'),
      })
    case 'create_manual_account': {
      const balanceDate = p.opening_balance_date
        ? ` · ${t('agents.proposal.summary.manualAccountDate', {
            label: t('accounts.balanceDate'),
            date: formatDate(String(p.opening_balance_date), dateLocale),
          })}`
        : ''
      return t('agents.proposal.summary.createManualAccount', {
        name: String(p.name ?? '?'),
        type: accountTypeLabel(p.type, t),
        currentBalance: t('agents.proposal.summary.manualAccountMoney', {
          label: t('accounts.currentBalance'),
          amount: fmt(p.current_balance ?? p.opening_balance, p.currency),
        }),
        openingBalance: t('agents.proposal.summary.manualAccountMoney', {
          label: t('accounts.openingBalanceDescription'),
          amount: fmt(p.opening_balance, p.currency),
        }),
        balanceDate,
      })
        + (d.name_collision ? `. ${t('agents.proposal.collision', { name: d.name_collision.name })}` : '')
    }
    case 'create_payee_rule':
      return t('agents.proposal.summary.createPayeeRule', {
        pattern: String(p.match_pattern ?? '?'),
        category: String((p.category_name as string) ?? p.category_id ?? '?'),
      })
    case 'create_rule':
      return `“${String(p.name ?? '?')}”`
    case 'update_rule': {
      const changes = (d.changes || {}) as Record<string, unknown>
      return `${String(tgt.name ?? '?')} → ${Object.keys(changes).join(', ')}`
    }
    case 'delete_rule':
      return `“${String(tgt.name ?? '?')}”`
    case 'create_transaction':
      return t('agents.proposal.summary.createTransaction', {
        description: String(p.description ?? '?'),
        amount: fmt(p.amount, p.currency),
        type: String(p.type ?? '?'),
        date: String(p.date ?? ''),
        account: String((p.account_name as string) ?? '?'),
      }) + (p.is_paid ? ` — ${t('transactions.paid')}` : '') + splitSummary(p as Record<string, unknown>, fmt)
    case 'create_recurring_transaction':
      return t('agents.proposal.summary.createRecurring', {
        description: String(p.description ?? '?'),
        amount: fmt(p.amount, p.currency),
        frequency: String(p.frequency ?? '?'),
        day: p.day_of_month ? `${p.day_of_month}` : '?',
        account: String((p.account_name as string) ?? '?'),
      }) + splitSummary(p as Record<string, unknown>, fmt)
    case 'update_recurring_transaction': {
      const changes = (d.changes || {}) as Record<string, unknown>
      const lines = Object.entries(changes).map(([k, v]) => {
        const before = tgt[k]
        return `${k}: ${String(before ?? '∅')} → ${String(v ?? '∅')}`
      })
      return t('agents.proposal.summary.updateRecurring', {
        description: String(tgt.description ?? '?'),
        changes: lines.join(', ') || '—',
      })
    }
    case 'cancel_recurring_transaction':
      return t(d.mode === 'delete' ? 'agents.proposal.summary.deleteRecurring' : 'agents.proposal.summary.deactivateRecurring', {
        description: String(tgt.description ?? '?'),
      })
    case 'update_routine': {
      const c = (d.changes || {}) as Record<string, unknown>
      const parts: string[] = []
      if (c.active === false) parts.push(t('agents.proposal.routineChange.pause'))
      if (c.active === true) parts.push(t('agents.proposal.routineChange.resume'))
      if (c.name) parts.push(t('agents.proposal.routineChange.name', { name: String(c.name) }))
      if (c.schedule) parts.push(describeSchedule(c.schedule as RoutineSchedule, t, dateLocale))
      if (c.notify) parts.push(t(`agents.routines.notify.${String(c.notify)}`))
      if (c.instructions) parts.push(t('agents.proposal.routineChange.instructions', { instructions: String(c.instructions) }))
      return t('agents.proposal.summary.updateRoutine', { name: String(tgt.name ?? '?'), changes: parts.join('; ') })
    }
    case 'delete_routine':
      return t('agents.proposal.summary.deleteRoutine', { name: String(tgt.name ?? '?') })
    case 'run_routine':
      return t('agents.proposal.summary.runRoutine', { name: String(tgt.name ?? '?') })
    case 'create_routine':
      return t('agents.proposal.summary.createRoutine', {
        name: String(p.name ?? '?'),
        when: p.schedule ? describeSchedule(p.schedule as RoutineSchedule, t, dateLocale) : '—',
        instructions: String(p.instructions ?? ''),
      })
    case 'create_goal':
      return t('agents.proposal.summary.createGoal', {
        name: String(p.name ?? '?'),
        target: fmt(p.target_amount, p.currency),
        deadline: p.deadline ? String(p.deadline) : '—',
      })
    case 'link_transfer':
    case 'unlink_transfer': {
      const legs = d.legs || []
      // Debit first: money leaves that account and lands in the credit one.
      const from = legs.find((l) => l.type === 'debit') ?? legs[0]
      const to = legs.find((l) => l !== from)
      return t(
        kind === 'link_transfer' ? 'agents.proposal.summary.linkTransfer' : 'agents.proposal.summary.unlinkTransfer',
        { from: legLabel(from, dateLocale), to: legLabel(to, dateLocale) },
      )
    }
    case 'update_goal': {
      const changes = (d.changes || {}) as Record<string, unknown>
      const lines = Object.entries(changes).map(([k, v]) => {
        const before = tgt[k]
        return `${k}: ${String(before ?? '∅')} → ${String(v ?? '∅')}`
      })
      return t('agents.proposal.summary.updateGoal', {
        name: String(tgt.name ?? '?'),
        changes: lines.join(', ') || '—',
      })
    }
    case 'update_budget': {
      const changes = (d.changes || {}) as Record<string, unknown>
      return t('agents.proposal.summary.updateBudget', {
        category: String((tgt.category_name as string) ?? tgt.category_id ?? '?'),
        month: String(tgt.month ?? '?'),
        before: fmt(tgt.amount, tgt.currency),
        after: fmt(changes.amount, tgt.currency),
      })
    }
    case 'update_manual_account': {
      const changes = (d.changes || {}) as Record<string, unknown>
      const changedFields = Object.entries(changes).map(([field, value]) => (
        t('agents.proposal.summary.manualAccountChange', {
          field: manualAccountFieldLabel(field, t),
          before: manualAccountChangeValue(field, tgt[field], tgt.currency, dateLocale, t),
          after: manualAccountChangeValue(field, value, tgt.currency, dateLocale, t),
        })
      ))
      return t('agents.proposal.summary.updateManualAccount', {
        name: String(tgt.name ?? '?'),
        currentBalance: t('agents.proposal.summary.manualAccountMoney', {
          label: t('accounts.currentBalance'),
          amount: fmt(tgt.current_balance, tgt.currency),
        }),
        changes: changedFields.join('. ') || t('agents.proposal.summary.manualAccountNoChanges'),
      })
        + (d.name_collision ? `. ${t('agents.proposal.collision', { name: d.name_collision.name })}` : '')
    }
    case 'delete_budget':
      return t(tgt.is_recurring ? 'agents.proposal.summary.deleteRecurringBudget' : 'agents.proposal.summary.deleteBudget', {
        category: String((tgt.category_name as string) ?? tgt.category_id ?? '?'),
        amount: fmt(tgt.amount, tgt.currency),
        month: String(tgt.month ?? '?'),
      })
    case 'update_transaction_notes': {
      const changes = (d.changes || {}) as Record<string, unknown>
      return t('agents.proposal.summary.updateTransactionNotes', {
        description: String(tgt.description ?? '?'),
        before: String(tgt.notes || '∅'),
        after: String(changes.notes || '∅'),
      })
    }
    // ProposalChanges lists what changes below the name.
    case 'update_transaction':
      return String(tgt.description ?? '?')
    case 'create_payee':
      return String(p.name ?? '?')
    case 'update_payee':
      return String(tgt.name ?? '?')
    case 'merge_payees':
      return `${(d.sources ?? []).map((source) => source.name).join(', ') || '?'} → ${String(tgt.name ?? '?')}`
    case 'create_category_group':
      return t('agents.proposal.summary.createCategoryGroup', {
        name: String(p.name ?? '?'),
      }) + (d.name_collision ? ` — ${t('agents.proposal.collision', { name: d.name_collision.name })}` : '')
    case 'create_asset': {
      const val = p.current_value ?? p.purchase_price
      const gain = d.implied_gain_loss
      const extras = [
        ...(p.sell_date
          ? [`${t('assets.sellDate')}: ${formatDate(String(p.sell_date), dateLocale)}`]
          : []),
        ...(p.sell_price != null
          ? [`${t('assets.sellPrice')}: ${formatAssetMoney(p.sell_price, p.currency, displayLocale)}`]
          : []),
        ...(gain
          ? [`${t('assets.gainLoss')}: ${formatAssetMoney(gain.amount, gain.currency, displayLocale)}`]
          : []),
      ]
      return t('agents.proposal.summary.createAsset', {
        name: String(p.name ?? '?'),
        type: assetTypeLabel(p.type, t),
        amount: val != null ? formatAssetMoney(val, p.currency, displayLocale) : '—',
      }) + extras.map((extra) => ` · ${extra}`).join('') + (d.name_collision ? ` — ${t('agents.proposal.collision', { name: d.name_collision.name })}` : '')
    }
    case 'update_asset': {
      const changes = (d.changes || {}) as Record<string, unknown>
      const formattedChanges = formatChangeEntries(
        changes,
        tgt,
        d.change_labels,
        t,
        dateLocale,
        displayLocale,
        new Set(['purchase_price', 'sell_price']),
        new Set(['purchase_date', 'sell_date', 'growth_start_date']),
        d.replaced_values,
      )
      const parts = [
        ...(formattedChanges ? [formattedChanges] : []),
        ...(d.regenerate_growth ? [t('agents.proposal.summary.regenerateGrowth')] : []),
        ...(d.removed_values?.length
          ? [
              t('agents.proposal.summary.assetValuesDeleted', {
                dates: d.removed_values.map((row) => formatDate(row.date, dateLocale)).join(', '),
              }),
            ]
          : []),
      ]
      return t('agents.proposal.summary.updateAsset', {
        name: String(tgt.name ?? '?'),
        changes: parts.join(', ') || '—',
      })
    }
    case 'archive_assets': {
      const items = d.affected ?? []
      const count = d.affected_count ?? items.length
      const names = items.map((a) => a.name ?? a.id).join(', ') || '?'
      return t(
        d.is_archived === false
          ? 'agents.proposal.summary.unarchiveAssets'
          : 'agents.proposal.summary.archiveAssets',
        { count, names },
      )
    }
    case 'asset_purchase_backfill': {
      const changes = (d.changes || {}) as Record<string, unknown>
      const parts: string[] = []
      if (changes.purchase_price !== undefined || changes.purchase_date !== undefined) {
        parts.push(
          t('agents.proposal.summary.assetBackfillPurchase', {
            amount: formatAssetMoney(
              changes.purchase_price ?? tgt.purchase_price,
              tgt.currency,
              displayLocale,
            ),
            date: changes.purchase_date
              ? formatDate(String(changes.purchase_date), dateLocale)
              : tgt.purchase_date
                ? formatDate(String(tgt.purchase_date), dateLocale)
                : '—',
          }),
        )
      }
      const entries = d.value_entries ?? d.values ?? []
      if (entries.length > 0) {
        parts.push(t('agents.proposal.summary.assetBackfillValues', { count: entries.length }))
      }
      const dates = (rows: { date: string }[]) =>
        rows.map((row) => formatDate(row.date, dateLocale)).join(', ')
      if (d.skipped_values?.length) {
        parts.push(
          t('agents.proposal.summary.assetBackfillSkipped', { dates: dates(d.skipped_values) }),
        )
      }
      // A day that gets a new value is replaced; any other is only deleted.
      const written = new Set((d.values ?? []).map((row) => row.date))
      const replaced = d.removed_values?.filter((row) => written.has(row.date)) ?? []
      const deleted = d.removed_values?.filter((row) => !written.has(row.date)) ?? []
      if (replaced.length) {
        parts.push(t('agents.proposal.summary.assetBackfillRemoved', { dates: dates(replaced) }))
      }
      if (deleted.length) {
        parts.push(t('agents.proposal.summary.assetValuesDeleted', { dates: dates(deleted) }))
      }
      if (d.result) {
        const money = (amount: number | null) =>
          amount == null ? '—' : formatAssetMoney(amount, tgt.currency, displayLocale)
        parts.push(
          `${t('assets.purchasePrice')}: ${money(d.result.purchase_price)}`,
          `${t('assets.currentValue')}: ${money(d.result.current_value)}`,
        )
      }
      return t('agents.proposal.summary.assetPurchaseBackfill', {
        name: String(tgt.name ?? '?'),
        details: parts.join(' · ') || '—',
      }) + (d.force ? ` — ${t('assets.synced')}` : '')
    }
    default:
      return ''
  }
}

function legLabel(leg: TransferLeg | undefined, dateLocale: string): string {
  if (!leg) return '?'
  const parts = [String(leg.account_name ?? leg.description ?? '?'), fmt(leg.amount, leg.currency)]
  if (leg.date) parts.push(`(${formatDate(leg.date, dateLocale)})`)
  return parts.join(' ')
}

function fmt(amount: unknown, currency: unknown): string {
  if (amount == null) return '?'
  const n = typeof amount === 'number' ? amount : Number(amount) || 0
  const c = typeof currency === 'string' ? currency : 'BRL'
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: c }).format(n)
  } catch {
    return `${c} ${n.toFixed(2)}`
  }
}

/** " · Food 120.00, Home 80.00" for a proposal split across categories,
 * so the user sees where the money goes before Apply. */
function splitSummary(p: Record<string, unknown>, format: typeof fmt): string {
  const block = p.category_lines as { lines?: Array<Record<string, unknown>> } | undefined
  if (!block?.lines?.length) return ''
  return ' · ' + block.lines
    .map((line) => `${String(line.category_name ?? '?')} ${format(line.amount, p.currency)}`)
    .join(', ')
}

/** The parts a proposal validated, in the shape the API takes, or undefined. */
function categoryLinesPayload(p: Record<string, unknown>) {
  const block = p.category_lines as { share_type?: string; lines?: Array<Record<string, unknown>> } | undefined
  if (!block || !Array.isArray(block.lines) || block.lines.length < 2) return undefined
  const percent = block.share_type === 'percent'
  return {
    share_type: percent ? 'percent' : 'exact',
    lines: block.lines.map((line) => (
      percent
        ? { category_id: String(line.category_id), share_pct: Number(line.share_pct) }
        : { category_id: String(line.category_id), amount: Number(line.amount) }
    )),
  }
}

function safeStringify(o: unknown): string {
  try {
    return JSON.stringify(o, null, 2)
  } catch {
    return String(o)
  }
}

function SplitPreview({ proposed }: { proposed?: Record<string, unknown> }) {
  const p = proposed || {}
  const splits = p.splits as { share_type?: string; items?: Array<Record<string, unknown>> } | undefined
  if (!splits || !Array.isArray(splits.items) || splits.items.length === 0) return null
  const groupName = (p.group_name as string) || ''
  const currency = typeof p.currency === 'string' ? p.currency : 'BRL'
  const shareType = splits.share_type || 'equal'
  return (
    <div className="mt-1.5 text-[12px] border rounded px-2 py-1.5 bg-background/40">
      <div className="text-muted-foreground mb-1">
        {groupName ? `${groupName} · ` : ''}{shareType}
      </div>
      <ul className="space-y-0.5">
        {splits.items.map((s, i) => (
          <li key={i} className="flex justify-between gap-3">
            <span>{String(s.member_name ?? s.member_id ?? '?')}</span>
            <span className="tabular-nums">
              {fmt(s.share_amount, currency)}
              {s.share_pct != null ? ` (${Number(s.share_pct)}%)` : ''}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

// The preview found the name taken; creating it anyway would make a duplicate.
function rejectNameCollision(data: ProposalData): void {
  if (data.name_collision) throw new Error(`The name is already used by ${data.name_collision.name}`)
}

// Each kind maps to one Securo endpoint already exposed via lib/api.ts.
// Returns a string ref (id of the new entity) when available — used as a
// breadcrumb in the localStorage record so a future "view created entity"
// affordance can deep-link to it.
async function applyProposal(data: ProposalData): Promise<string | void> {
  const p = (data.proposed || {}) as Record<string, unknown>
  switch (data.kind) {
    case 'categorize': {
      const ids = (data.affected || []).map((a) => a.id)
      const res = await transactions.bulkCategorize(ids, data.target_category!.id)
      return `${res.updated} updated`
    }
    case 'create_category': {
      rejectNameCollision(data)
      const c = await categories.create({
        name: String(p.name),
        group_id: (p.group_id as string) || undefined,
        icon: (p.icon as string) || undefined,
        color: (p.color as string) || undefined,
        is_income: p.is_income === true,
      })
      return c.id
    }
    case 'create_budget': {
      const b = await budgets.create({
        category_id: String(p.category_id),
        amount: Number(p.amount),
        month: String(p.month),
        // A budget proposed for every month is created for every month.
        is_recurring: p.is_recurring === true,
      })
      return b.id
    }
    case 'create_manual_account': {
      const account = await accounts.create({
        name: String(p.name),
        type: String(p.type),
        currency: String(p.currency),
        balance: Number(p.opening_balance),
        balance_date: (p.opening_balance_date as string) || undefined,
      })
      return account.id
    }
    case 'create_payee_rule': {
      const r = await rules.create({
        name: `Rule: ${String(p.match_pattern).slice(0, 60)}`,
        conditions_op: 'and',
        conditions: [
          { field: 'description', op: 'contains', value: String(p.match_pattern) },
        ],
        actions: [{ op: 'set_category', value: String(p.category_id) }],
        priority: 10,
        is_active: true,
      })
      return r.id
    }
    case 'create_rule': {
      const r = await rules.create(p as unknown as Parameters<typeof rules.create>[0])
      return r.id
    }
    case 'update_rule': {
      const id = String((data.target as Record<string, unknown>).id)
      await rules.update(id, (data.changes || {}) as Parameters<typeof rules.update>[1])
      return id
    }
    case 'delete_rule': {
      const id = String((data.target as Record<string, unknown>).id)
      await rules.delete(id)
      return id
    }
    case 'create_transaction': {
      // If the proposal includes group splits, translate the agent's
      // {member_id, share_amount, share_pct} preview into the API's
      // {group_member_id, share_amount, share_pct} schema. The backend
      // service re-runs the math in `equal` mode so passing the per-
      // member amounts back is not required, but we keep them so an
      // exact/percent split round-trips identically to the preview.
      const splitsBlock = p.splits as { share_type?: string; items?: Array<Record<string, unknown>> } | undefined
      const splitsPayload = splitsBlock && Array.isArray(splitsBlock.items) && splitsBlock.items.length > 0
        ? {
            share_type: String(splitsBlock.share_type || 'equal'),
            splits: splitsBlock.items.map((it) => ({
              group_member_id: String(it.member_id),
              ...(it.share_amount != null ? { share_amount: Number(it.share_amount) } : {}),
              ...(it.share_pct != null ? { share_pct: Number(it.share_pct) } : {}),
            })),
          }
        : undefined
      const linesPayload = categoryLinesPayload(p)
      const t = await transactions.create({
        description: String(p.description),
        amount: Number(p.amount),
        currency: (p.currency as string) || undefined,
        type: (p.type as string) || undefined,
        date: (p.date as string) || undefined,
        account_id: (p.account_id as string) || undefined,
        category_id: (p.category_id as string) || undefined,
        notes: (p.notes as string) || undefined,
        ...(p.is_paid ? { is_paid: true } : {}),
        ...(splitsPayload ? { splits: splitsPayload } : {}),
        ...(linesPayload ? { category_lines: linesPayload, category_id: undefined } : {}),
      } as Parameters<typeof transactions.create>[0])
      return t.id
    }
    case 'create_recurring_transaction': {
      const rt = await recurring.create({
        description: String(p.description),
        amount: Number(p.amount),
        currency: (p.currency as string) || undefined,
        type: (p.type as string) || undefined,
        frequency: (p.frequency as string) || undefined,
        day_of_month: (p.day_of_month as number) ?? undefined,
        start_date: (p.start_date as string) || undefined,
        end_date: (p.end_date as string) || undefined,
        account_id: (p.account_id as string) || undefined,
        category_id: (p.category_id as string) || undefined,
        // Every occurrence of the bill starts with these parts.
        ...(categoryLinesPayload(p) ? { category_lines: categoryLinesPayload(p), category_id: undefined } : {}),
      } as Parameters<typeof recurring.create>[0])
      return rt.id
    }
    case 'update_recurring_transaction': {
      const id = String((data.target as Record<string, unknown>).id)
      await recurring.update(id, (data.changes || {}) as Parameters<typeof recurring.update>[1])
      return id
    }
    case 'cancel_recurring_transaction': {
      const id = String((data.target as Record<string, unknown>).id)
      if (data.mode === 'delete') {
        await recurring.delete(id)
      } else {
        await recurring.update(id, { is_active: false } as Parameters<typeof recurring.update>[1])
      }
      return id
    }
    case 'update_routine': {
      const id = String((data.target as Record<string, unknown>).id)
      await agents.routines.update(id, (data.changes || {}) as Parameters<typeof agents.routines.update>[1])
      return id
    }
    case 'delete_routine': {
      const id = String((data.target as Record<string, unknown>).id)
      await agents.routines.remove(id)
      return id
    }
    case 'run_routine': {
      const id = String((data.target as Record<string, unknown>).id)
      await agents.routines.runNow(id)
      return id
    }
    case 'create_routine': {
      const agentId = String(p.agent_id ?? '')
      if (!agentId) throw new Error('no agent')
      const r = await agents.routines.create(agentId, {
        name: String(p.name),
        instructions: String(p.instructions),
        schedule: p.schedule as RoutineSchedule,
        notify: (p.notify as 'new' | 'always') || 'new',
      })
      return r.id
    }
    case 'create_goal': {
      const g = await goals.create({
        name: String(p.name),
        target_amount: Number(p.target_amount),
        currency: (p.currency as string) || undefined,
        deadline: (p.deadline as string) || undefined,
        initial_amount: (p.initial_amount as number) ?? undefined,
        icon: (p.icon as string) || undefined,
        color: (p.color as string) || undefined,
      } as Parameters<typeof goals.create>[0])
      return g.id
    }
    case 'link_transfer': {
      const res = await transactions.linkTransfer(data.transaction_ids || [])
      return res.transfer_pair_id
    }
    case 'unlink_transfer': {
      const pairId = String(data.transfer_pair_id)
      await transactions.unlinkTransfer(pairId)
      return pairId
    }
    case 'update_goal': {
      const id = String((data.target as Record<string, unknown>).id)
      await goals.update(id, (data.changes || {}) as Parameters<typeof goals.update>[1])
      return id
    }
    case 'update_budget': {
      // Only the amount goes out, the same edit the budgets page makes.
      const id = String((data.target as Record<string, unknown>).id)
      await budgets.update(id, { amount: Number((data.changes as Record<string, unknown>).amount) })
      return id
    }
    case 'update_manual_account': {
      const id = String((data.target as Record<string, unknown>).id)
      const c = (data.changes || {}) as Record<string, unknown>
      const payload: Record<string, unknown> = {}
      if (c.opening_balance !== undefined) payload.balance = Number(c.opening_balance)
      if (c.opening_balance_date !== undefined) payload.balance_date = c.opening_balance_date as string
      if (typeof c.name === 'string') payload.name = c.name
      if (typeof c.type === 'string') payload.type = c.type
      await accounts.update(
        id,
        payload as Parameters<typeof accounts.update>[1],
      )
      return id
    }
    case 'delete_budget': {
      const id = String((data.target as Record<string, unknown>).id)
      await budgets.delete(id)
      return id
    }
    case 'update_transaction_notes': {
      // Only `notes` goes out, so the edit cannot reach amount, date or account.
      const id = String((data.target as Record<string, unknown>).id)
      const notes = (data.changes as Record<string, unknown> | undefined)?.notes
      await transactions.update(id, { notes: typeof notes === 'string' ? notes : null })
      return id
    }
    case 'update_transaction': {
      const id = String((data.target as Record<string, unknown>).id)
      await transactions.update(id, (data.changes || {}) as Parameters<typeof transactions.update>[1])
      return id
    }
    case 'create_payee': {
      const payee = await payees.create({ ...p, name: String(p.name) })
      return payee.id
    }
    case 'update_payee': {
      const id = String((data.target as Record<string, unknown>).id)
      await payees.update(id, (data.changes || {}) as Parameters<typeof payees.update>[1])
      return id
    }
    case 'merge_payees': {
      const id = String((data.target as Record<string, unknown>).id)
      await payees.merge(id, (data.sources ?? []).map((source) => source.id))
      return id
    }
    case 'create_category_group': {
      rejectNameCollision(data)
      const g = await categoryGroups.create({
        name: String(p.name),
        icon: (p.icon as string) || undefined,
        color: (p.color as string) || undefined,
      })
      return g.id
    }
    case 'create_asset': {
      const payload: Record<string, unknown> = { ...p }
      delete payload.group_name
      const created = await assets.create(payload as Parameters<typeof assets.create>[0])
      return created.id
    }
    case 'update_asset': {
      const id = String((data.target as Record<string, unknown>).id)
      const raw: Record<string, unknown> = { ...((data.changes || {}) as Record<string, unknown>) }
      const valueEntry = raw.value_entry as { amount: number; date: string } | undefined
      delete raw.value_entry
      delete raw.group_name
      if (Object.keys(raw).length > 0 || data.regenerate_growth) {
        await assets.update(
          id,
          raw as Parameters<typeof assets.update>[1],
          data.regenerate_growth ? { regenerateGrowth: true } : undefined,
        )
      }
      if (valueEntry) {
        await assets.setDayValue(id, {
          amount: Number(valueEntry.amount),
          date: String(valueEntry.date),
        })
      }
      return id
    }
    case 'archive_assets': {
      const ids = data.asset_ids?.length
        ? data.asset_ids
        : (data.affected ?? []).map((a) => a.id)
      const targetArchived = data.is_archived ?? true
      const result = await assets.archiveBatch(ids, targetArchived)
      const missingIds = Array.from(
        new Set([...(data.missing_ids ?? []), ...(result.missing_ids ?? [])]),
      )
      if (missingIds.length > 0) {
        throw new StaleArchiveProposalError(missingIds, result.updated_count)
      }
      return `${result.updated_count} updated`
    }
    case 'asset_purchase_backfill': {
      const id = String((data.target as Record<string, unknown>).id)
      const raw: Record<string, unknown> = { ...((data.changes || {}) as Record<string, unknown>) }
      const entries = data.value_entries ?? data.values ?? []
      if (data.lot_backfill) {
        await assets.backfill(id, {
          ...(data.force ? { force: true } : {}),
          ...data.lot_backfill,
        })
        return id
      }
      await assets.backfill(id, {
        ...(data.force ? { force: true } : {}),
        ...(raw.purchase_date !== undefined ? { purchase_date: String(raw.purchase_date) } : {}),
        ...(raw.purchase_price !== undefined ? { purchase_price: Number(raw.purchase_price) } : {}),
        values: entries.map((entry) => ({
          date: String(entry.date),
          amount: Number(entry.amount),
        })),
      })
      return id
    }
  }
}
