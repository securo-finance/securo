import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDateLocale, useDisplayLocaleFailed, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { getAccountName, sortAccountsByDisplayName } from '@/lib/account-utils'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  Link2,
  Receipt,
  TrendingDown,
  TrendingUp,
  Trash2,
  UserPlus,
  Wallet,
} from 'lucide-react'
import {
  Bar,
  BarChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
} from 'recharts'

import {
  groups as groupsApi,
  accounts as accountsApi,
  transactions as transactionsApi,
  type GroupMemberPayload,
  type GroupSettlementPayload,
} from '@/lib/api'
import { localDateString } from '@/lib/date-utils'
import { linkableAmount } from '@/lib/group-paybacks'
import { extractApiError } from '@/lib/api-errors'
import { MemberForm } from '@/components/member-form'
import { SettlementReceiverLinkDialog } from '@/components/settlement-receiver-link-dialog'
import { Hint } from '@/components/ui/tooltip'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { CategoryIcon } from '@/components/category-icon'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { PageHeader } from '@/components/page-header'
import type { GroupMember, GroupSettlement, Transaction } from '@/types'
import { formatAmountInput, formatCurrency, formatPercent, readTypedAmount, roundHalfUp } from '@/lib/format'

function SectionCard({ children }: { children: React.ReactNode }) {
  return (
    <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
      {children}
    </div>
  )
}

function SectionHeader({
  title,
  description,
  action,
}: {
  title: string
  description?: string
  action?: React.ReactNode
}) {
  return (
    <div className="px-4 sm:px-5 py-4 border-b border-border flex flex-wrap items-center justify-between gap-2">
      <div className="min-w-0">
        <p className="text-sm font-semibold text-foreground">{title}</p>
        {description && (
          <p className="text-xs text-muted-foreground mt-0.5">{description}</p>
        )}
      </div>
      {action}
    </div>
  )
}

interface KpiBreakdownItem {
  name: string
  amountText: string
}

function KpiCard({
  label,
  value,
  icon: Icon,
  tone,
  breakdown,
  className = '',
}: {
  label: string
  value: string
  icon: React.ComponentType<{ size?: number; className?: string }>
  tone?: 'positive' | 'negative' | 'neutral'
  breakdown?: KpiBreakdownItem[]
  className?: string
}) {
  const [open, setOpen] = useState(false)
  const toneClass =
    tone === 'positive'
      ? 'text-emerald-600'
      : tone === 'negative'
        ? 'text-rose-500'
        : 'text-foreground'
  const hasBreakdown = !!breakdown && breakdown.length > 0
  return (
    <div className={`min-w-0 bg-card rounded-xl border border-border shadow-sm p-3 sm:p-4 ${className}`}>
      <button
        type="button"
        className={`w-full text-start ${hasBreakdown ? 'cursor-pointer' : 'cursor-default'}`}
        onClick={() => hasBreakdown && setOpen((o) => !o)}
        disabled={!hasBreakdown}
        aria-expanded={open}
      >
        <div className="flex items-center justify-between gap-1">
          <p className="text-[10px] sm:text-xs font-medium text-muted-foreground uppercase tracking-wide">
            {label}
          </p>
          <div className="flex shrink-0 items-center gap-1 text-muted-foreground" aria-hidden="true">
            <Icon size={14} />
            {hasBreakdown && (
              <ChevronDown
                size={14}
                className={`transition-transform ${open ? 'rotate-180' : ''}`}
              />
            )}
          </div>
        </div>
        <p className={`break-words text-base sm:text-2xl font-bold tabular-nums mt-1 ${toneClass}`}>
          {value}
        </p>
      </button>
      {open && hasBreakdown && (
        <ul className="mt-2 pt-2 border-t border-border space-y-1 text-xs text-muted-foreground">
          {breakdown!.map((b, i) => (
            <li key={i} className="flex flex-col gap-0.5 sm:flex-row sm:justify-between sm:gap-2">
              <span className="min-w-0 break-words">{b.name}</span>
              <span className="max-w-full shrink-0 tabular-nums text-foreground [overflow-wrap:anywhere]">
                {b.amountText}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export default function GroupDetailPage() {
  const { id } = useParams<{ id: string }>()
  const groupId = id ?? ''
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { user } = useAuth()
  const { canWrite } = useWorkspace()

  const { data: group, isLoading: loadingGroup } = useQuery({
    queryKey: ['groups', groupId],
    queryFn: () => groupsApi.get(groupId),
    enabled: !!groupId,
  })

  // Linked members get a read-only view of the group.
  const isOwner = group?.is_owner ?? false
  // The member that represents the current viewer. The server sets
  // is_self per request: the member linked to the viewer, or the owner's
  // own unlinked member when the viewer is the owner.
  const viewerMember = useMemo(
    () => group?.members.find((m) => m.is_self),
    [group?.members],
  )
  // The owner's member, when the owner is in the group under their account.
  const ownerUserId = group?.user_id
  const ownerMember = useMemo(
    () => group?.members.find((m) => m.linked_user_id === ownerUserId),
    [group?.members, ownerUserId],
  )

  const { data: balances } = useQuery({
    queryKey: ['groups', groupId, 'balances'],
    queryFn: () => groupsApi.balances(groupId),
    enabled: !!groupId,
  })

  const { data: settlements } = useQuery({
    queryKey: ['groups', groupId, 'settlements'],
    queryFn: () => groupsApi.settlements.list(groupId),
    enabled: !!groupId,
  })

  // The recent-activity list stays capped — it feeds the "Recent
  // transactions" card and nothing else.
  const { data: groupTxs } = useQuery({
    queryKey: ['groups', groupId, 'transactions'],
    queryFn: () => groupsApi.transactions(groupId, 20),
    enabled: !!groupId,
  })

  // Totals come from the server so they describe the whole group rather
  // than whatever happens to be on the first page of the list.
  const { data: summary, isError: summaryFailed } = useQuery({
    queryKey: ['groups', groupId, 'summary'],
    queryFn: () => groupsApi.summary(groupId),
    enabled: !!groupId,
  })

  // ── Member management ────────────────────────────────────────
  const [memberDialogOpen, setMemberDialogOpen] = useState(false)
  const [editingMember, setEditingMember] = useState<GroupMember | null>(null)
  const [memberName, setMemberName] = useState('')
  const [memberEmail, setMemberEmail] = useState('')
  // The Securo user this member should be linked to (if any). When set,
  // name+email are derived from that user and the inputs are locked —
  // is_self is auto-inferred (true iff the linked user is the viewer).
  const [memberLinkedUserId, setMemberLinkedUserId] = useState<string | null>(null)

  const memberMutation = useMutation({
    mutationFn: (payload: GroupMemberPayload) =>
      editingMember
        ? groupsApi.members.update(groupId, editingMember.id, payload)
        : groupsApi.members.create(groupId, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups', groupId] })
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'balances'] })
      setMemberDialogOpen(false)
      setEditingMember(null)
      toast.success(editingMember ? t('splitGroups.memberUpdated') : t('splitGroups.memberAdded'))
    },
    onError: (err: unknown) => {
      const detail =
        err && typeof err === 'object' && 'response' in err
          ? (err as { response?: { data?: { detail?: string } } }).response?.data?.detail
          : undefined
      toast.error(detail ?? t('common.error'))
    },
  })

  const deleteMemberMutation = useMutation({
    mutationFn: (memberId: string) => groupsApi.members.delete(groupId, memberId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups', groupId] })
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'balances'] })
      setMemberDialogOpen(false)
      setEditingMember(null)
      toast.success(t('splitGroups.memberDeleted'))
    },
    onError: (err: unknown) => {
      const detail =
        err && typeof err === 'object' && 'response' in err
          ? (err as { response?: { data?: { detail?: string } } }).response?.data?.detail
          : undefined
      toast.error(detail ?? t('common.error'))
    },
  })

  const openCreateMember = () => {
    setEditingMember(null)
    setMemberName('')
    setMemberEmail('')
    setMemberLinkedUserId(null)
    setMemberDialogOpen(true)
  }

  const openEditMember = (member: GroupMember) => {
    setEditingMember(member)
    setMemberName(member.name)
    setMemberEmail(member.email ?? '')
    setMemberLinkedUserId(member.linked_user_id)
    setMemberDialogOpen(true)
  }

  const saveMember = () => {
    // is_self is derived: a linked-to-viewer member is always "you".
    // Unlinked members can still represent the viewer if explicitly the
    // first member of their own group (legacy data) — we preserve that
    // flag during edits via the existing record.
    const linkedToViewer =
      memberLinkedUserId !== null && memberLinkedUserId === user?.id
    const is_self = linkedToViewer || (!memberLinkedUserId && (editingMember?.is_self ?? false))
    memberMutation.mutate({
      name: memberName.trim(),
      email: memberEmail.trim() || null,
      is_self,
    })
  }


  // ── Settle-up ────────────────────────────────────────────────
  const [settleOpen, setSettleOpen] = useState(false)
  const [settleFrom, setSettleFrom] = useState('')
  const [settleTo, setSettleTo] = useState('')
  const [settleAmount, setSettleAmount] = useState('')
  // The amount is typed and read in the workspace number format ("12,50" in
  // pt-BR). The notation is taken when the dialog opens and kept while it
  // is open, so text is read in the format it was written in; while the
  // format is still a guess, "1.234" and "1,234" are refused. Settlements
  // are stored in cents, so a third decimal is refused too.
  const localeSettled = useDisplayLocaleSettled()
  const localeFailed = useDisplayLocaleFailed()
  const [settleNotation, setSettleNotation] = useState({ locale, guessed: true })
  const settleTyped = settleAmount.trim() === ''
    ? null
    : readTypedAmount(settleAmount, settleNotation.locale, settleNotation.guessed)
  const settleRead = settleTyped !== null && roundHalfUp(settleTyped, 2) === settleTyped ? settleTyped : null
  const settleUnreadable = settleAmount.trim() !== '' && settleRead === null
  const [settleDate, setSettleDate] = useState(localDateString)
  const [settleNotes, setSettleNotes] = useState('')
  const [settleCurrency, setSettleCurrency] = useState('USD')
  // Optional ledger integration for the payer: 'none' records the
  // settlement only, 'create' makes a fresh debit, 'existing' links a
  // transaction the payer already has.
  const [settleTxMode, setSettleTxMode] = useState<'none' | 'create' | 'existing'>('none')
  const [settleAccountId, setSettleAccountId] = useState('')
  // The transaction picked to link, plus the search box state. We keep
  // the whole object so the selection stays visible even after the
  // search term changes and it drops out of the result list.
  const [settlePickedTx, setSettlePickedTx] = useState<Transaction | null>(null)
  const [settleTxSearch, setSettleTxSearch] = useState('')
  const [settleTxQuery, setSettleTxQuery] = useState('')

  // Accounts of the requesting user — needed only when the optional
  // "create transaction" toggle is enabled.
  const { data: accountsList } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
    enabled: settleOpen,
  })

  // Debounce the transaction search so we don't hit the API on every
  // keystroke (mirrors the transactions page pattern).
  useEffect(() => {
    const id = setTimeout(() => setSettleTxQuery(settleTxSearch), 300)
    return () => clearTimeout(id)
  }, [settleTxSearch])

  // Transactions to link instead of creating one, searched server-side and
  // capped: the payer's debits, or the credit that already arrived when the
  // viewer is the one being paid.
  const settleAsReceiver =
    !!group?.is_owner && !!viewerMember && settleTo === viewerMember.id && settleFrom !== viewerMember.id
  const { data: settleTxOptions } = useQuery({
    queryKey: ['settle-tx-options', settleTxQuery, settleAsReceiver],
    queryFn: () =>
      transactionsApi.list({
        type: settleAsReceiver ? 'credit' : 'debit',
        q: settleTxQuery || undefined,
        limit: 20,
        sort_by: 'date',
        sort_dir: 'desc',
      }),
    enabled: settleOpen && settleTxMode === 'existing',
  })
  // A credit the group already paid back in full has nothing left to link.
  const settleTxChoices = (settleTxOptions?.items ?? []).filter(
    (tx) => linkableAmount(tx) > 0,
  )

  const settlementMutation = useMutation({
    mutationFn: (payload: GroupSettlementPayload) =>
      groupsApi.settlements.create(groupId, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'settlements'] })
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'balances'] })
      setSettleOpen(false)
      toast.success(t('splitGroups.settled'))
    },
    onError: (err: unknown) => {
      // The API answers in English; the toast follows the user's language.
      toast.error(extractApiError(err, t('common.error')))
    },
  })

  // The settlement whose incoming side the viewer, being paid, is linking.
  const [linkingSettlement, setLinkingSettlement] = useState<GroupSettlement | null>(null)

  const deleteSettlementMutation = useMutation({
    mutationFn: (settlementId: string) =>
      groupsApi.settlements.delete(groupId, settlementId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'settlements'] })
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'balances'] })
    },
    onError: (err: unknown) => {
      toast.error(extractApiError(err, t('common.error')))
    },
  })

  const openSettleUp = (
    from?: string,
    to?: string,
    amount?: number,
    currency?: string,
  ) => {
    const notation = { locale, guessed: localeFailed || !localeSettled }
    setSettleNotation(notation)
    setSettleFrom(from ?? '')
    setSettleTo(to ?? '')
    setSettleAmount(amount != null ? formatAmountInput(amount, notation.locale, 2, 2) : '')
    setSettleDate(localDateString())
    setSettleNotes('')
    // Use the line's currency when settling a specific debt, falling
    // back to the group's default for free-form settlements. This
    // matters when the same group has cross-currency debts.
    setSettleCurrency(currency ?? group?.default_currency ?? 'USD')
    setSettleTxMode('none')
    setSettleAccountId('')
    setSettlePickedTx(null)
    setSettleTxSearch('')
    setSettleTxQuery('')
    setSettleOpen(true)
  }

  const saveSettlement = () => {
    if (!settleFrom || !settleTo || settleRead === null) return
    const payload: GroupSettlementPayload = {
      from_member_id: settleFrom,
      to_member_id: settleTo,
      amount: settleRead,
      currency: settleCurrency,
      date: settleDate,
      notes: settleNotes.trim() || null,
    }
    if (settleTxMode === 'create' && settleAccountId) {
      // The payer's debit, or the credit of the member being paid.
      payload[settleAsReceiver ? 'receiver_account_id' : 'account_id'] = settleAccountId
    } else if (settleTxMode === 'existing' && settlePickedTx) {
      payload[settleAsReceiver ? 'receiver_transaction_id' : 'transaction_id'] = settlePickedTx.id
    }
    settlementMutation.mutate(payload)
  }

  // Lookup helpers
  const memberById = useMemo(() => {
    const map = new Map<string, GroupMember>()
    for (const m of group?.members ?? []) map.set(m.id, m)
    return map
  }, [group?.members])

  const memberName_ = (memberId: string) => memberById.get(memberId)?.name ?? '—'

  // ── KPIs ─────────────────────────────────────────────────────
  const groupCurrency = group?.default_currency ?? 'USD'

  // One flag for everything the summary feeds. Without it the KPI reads
  // 0 while the request is still in flight, and a failed background
  // refetch leaves TanStack's cached data in place — so the KPI would say
  // "—" while the charts below kept drawing the stale numbers.
  const summaryReady = !!summary && !summaryFailed
  const totalMoved = Number(summary?.total_moved ?? 0)

  // Balance lines are already relative to the viewer: a positive amount
  // means that member owes the viewer, a negative one that the viewer
  // owes them. KPIs roll up across currencies using each line's
  // amount_in_default_currency (FX-converted server-side). Filtering by
  // a single currency would otherwise hide debts in another currency
  // — e.g. a EUR-only line wouldn't show up for a USD-default group.
  //
  // A viewer who is neither the owner nor in the group (a workspace
  // member) has no member of their own. When the owner isn't a member
  // either, the lines come back from the owner's side: they are the
  // owner's debts, so they are shown in the third person and kept out of
  // the viewer's KPIs.
  const ownerSideLines = !isOwner && !!balances && !balances.self_member_id
  const viewerLines = useMemo(
    () => (balances && !ownerSideLines ? balances.lines : []),
    [balances, ownerSideLines],
  )

  const owedToViewer = useMemo(
    () =>
      viewerLines
        .filter((l) => l.amount > 0)
        .reduce((s, l) => s + Number(l.amount_in_default_currency), 0),
    [viewerLines],
  )

  const viewerOwes = useMemo(
    () =>
      Math.abs(
        viewerLines
          .filter((l) => l.amount < 0)
          .reduce((s, l) => s + Number(l.amount_in_default_currency), 0),
      ),
    [viewerLines],
  )

  // Per-line breakdown for the two debt KPIs. Each row shows the other
  // party's name and the amount in its native currency — so a EUR line
  // stays "€100" instead of being lossy-rolled into the USD KPI total.
  const memberNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const m of group?.members ?? []) map.set(m.id, m.name)
    return map
  }, [group?.members])

  const owedToViewerBreakdown = useMemo<KpiBreakdownItem[]>(() => {
    return viewerLines
      .filter((l) => l.amount > 0)
      .map((l) => ({
        name: memberNameById.get(l.member_id) ?? '—',
        amountText: formatCurrency(Number(l.amount), l.currency, locale),
      }))
  }, [viewerLines, memberNameById, locale])

  const viewerOwesBreakdown = useMemo<KpiBreakdownItem[]>(() => {
    return viewerLines
      .filter((l) => l.amount < 0)
      .map((l) => ({
        name: memberNameById.get(l.member_id) ?? '—',
        amountText: formatCurrency(Math.abs(Number(l.amount)), l.currency, locale),
      }))
  }, [viewerLines, memberNameById, locale])

  const monthlyData = useMemo(() => {
    if (!summary) return []
    return summary.months.map(({ month, total }) => ({
      // Local date from the parts: new Date('2026-03-01') is UTC midnight,
      // which lands in February for anyone west of Greenwich.
      month: new Date(Number(month.slice(0, 4)), Number(month.slice(5, 7)) - 1, 1)
        .toLocaleString(dateLocale, { month: 'short' }),
      total: Number(Number(total).toFixed(2)),
    }))
  }, [summary, dateLocale])

  // Shape the server's per-category totals for the stacked bar.
  const categoryBreakdown = useMemo(() => {
    if (!summary) return [] as { id: string; name: string; color: string; total: number }[]
    return summary.categories.map((c) => ({
      id: c.category_id ?? 'uncategorized',
      name: c.name ?? t('splitGroups.uncategorized'),
      color: c.color ?? '#6B7280',
      total: Number(c.total),
    }))
  }, [summary, t])

  const categoryBreakdownTotal = useMemo(
    () => categoryBreakdown.reduce((s, c) => s + c.total, 0),
    [categoryBreakdown],
  )

  if (loadingGroup) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-12 w-64" />
        <Skeleton className="h-32 w-full" />
        <Skeleton className="h-32 w-full" />
      </div>
    )
  }
  if (!group) {
    return <div className="text-muted-foreground">{t('splitGroups.notFound')}</div>
  }

  return (
    <div className="space-y-4">
      <PageHeader
        section={
          <>
            <span className="hidden sm:inline">{t('splitGroups.section')}</span>
            <Link to="/groups" className="inline-flex min-h-10 items-center gap-1.5 text-sm hover:text-foreground sm:hidden">
              <ArrowLeft size={14} className="rtl:rotate-180" />
              {t('splitGroups.title')}
            </Link>
          </>
        }
        title={group.name}
        action={
          <div className={`flex items-center gap-2 ${isOwner ? 'max-sm:hidden' : ''}`}>
            {!isOwner && (
              <span className="text-xs bg-muted text-muted-foreground px-2 py-1 rounded-full">
                {t('splitGroups.sharedWithYou')}
              </span>
            )}
            <Button variant="outline" className="hidden sm:inline-flex" onClick={() => navigate('/groups')}>
              <ArrowLeft size={14} className="me-1" />
              {t('common.back')}
            </Button>
          </div>
        }
      />

      {/* KPI row */}
      <div className="grid grid-cols-2 items-start gap-3 sm:grid-cols-3 sm:items-stretch sm:gap-4">
        <KpiCard
          label={t('splitGroups.kpiTotalMoved')}
          value={summaryReady ? formatCurrency(totalMoved, groupCurrency, locale) : '—'}
          icon={Wallet}
          className="col-span-2 sm:col-span-1"
        />
        <KpiCard
          label={t(isOwner ? 'splitGroups.kpiOwedToYou' : 'splitGroups.kpiOwedToYouAsMember')}
          value={formatCurrency(owedToViewer, groupCurrency, locale)}
          icon={TrendingUp}
          tone={owedToViewer > 0 ? 'positive' : 'neutral'}
          breakdown={owedToViewerBreakdown}
        />
        <KpiCard
          label={t('splitGroups.kpiYouOwe')}
          value={formatCurrency(viewerOwes, groupCurrency, locale)}
          icon={TrendingDown}
          tone={viewerOwes > 0 ? 'negative' : 'neutral'}
          breakdown={viewerOwesBreakdown}
        />
      </div>

      {/* Spending trend (compact) */}
      {summaryReady && monthlyData.length > 1 && (
        <SectionCard>
          <SectionHeader
            title={t('splitGroups.spendingTrend')}
            description={t('splitGroups.spendingTrendHint')}
          />
          <div className="px-2 py-3">
            <ResponsiveContainer width="100%" height={120}>
              <BarChart data={monthlyData}>
                <XAxis
                  dataKey="month"
                  tick={{ fontSize: 11 }}
                  axisLine={false}
                  tickLine={false}
                />
                <Tooltip
                  cursor={{ fill: 'var(--muted)' }}
                  contentStyle={{
                    fontSize: 12,
                    borderRadius: 8,
                    border: '1px solid var(--border)',
                    background: 'var(--card)',
                  }}
                  formatter={(v) => formatCurrency(Number(v ?? 0), groupCurrency, locale)}
                />
                <Bar dataKey="total" fill={group.color} radius={[4, 4, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </SectionCard>
      )}

      {/* Category distribution — single horizontal stacked bar split
          by category, with a legend showing absolute and % per slice. */}
      {summaryReady && categoryBreakdownTotal > 0 && (
        <SectionCard>
          <SectionHeader
            title={t('splitGroups.byCategory')}
            description={t('splitGroups.byCategoryHint')}
          />
          <div className="px-4 py-3 space-y-3">
            <div className="flex h-3 w-full overflow-hidden rounded-full bg-muted">
              {categoryBreakdown.map((c) => {
                const pct = (c.total / categoryBreakdownTotal) * 100
                return (
                  <div
                    key={c.id}
                    style={{ width: `${pct}%`, backgroundColor: c.color }}
                    title={`${c.name} · ${formatCurrency(c.total, groupCurrency, locale)} (${formatPercent(pct, locale, { digits: 1 })})`}
                  />
                )
              })}
            </div>
            <ul className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 text-xs">
              {categoryBreakdown.map((c) => {
                const pct = (c.total / categoryBreakdownTotal) * 100
                return (
                  <li key={c.id} className="flex items-center justify-between gap-2">
                    <span className="flex items-center gap-2 min-w-0">
                      <span
                        className="h-2.5 w-2.5 rounded-full shrink-0"
                        style={{ backgroundColor: c.color }}
                      />
                      <span className="truncate">{c.name}</span>
                    </span>
                    <span className="tabular-nums whitespace-nowrap text-muted-foreground">
                      {formatCurrency(c.total, groupCurrency, locale)} · {formatPercent(pct, locale, { digits: 0 })}
                    </span>
                  </li>
                )
              })}
            </ul>
          </div>
        </SectionCard>
      )}

      {/* 2×2 grid: members + balances on top, transactions + settlements below */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 sm:gap-4">
      {/* Members */}
      <SectionCard>
        <SectionHeader
          title={t('splitGroups.members')}
          action={
            isOwner && canWrite ? (
              <Button size="sm" className="gap-1.5 h-8" onClick={openCreateMember}>
                <UserPlus size={13} />
                {t('splitGroups.addMember')}
              </Button>
            ) : undefined
          }
        />
        {group.members.length === 0 ? (
          <div className="text-center py-8 text-muted-foreground text-sm">
            {t('splitGroups.noMembers')}
          </div>
        ) : (
          <ul className="divide-y divide-border">
            {group.members.map((member) => (
              <li key={member.id} className="flex items-center justify-between gap-2 px-4 py-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="min-w-0 break-words text-sm font-medium">{member.name}</span>
                    {/* "(you)" marks the viewer; a linked viewer sees
                        the owner's member as "(owner)". */}
                    {viewerMember?.id === member.id ? (
                      <span className="text-xs bg-primary/10 text-primary px-2 py-0.5 rounded-full">
                        {t('splitGroups.you')}
                      </span>
                    ) : ownerMember?.id === member.id ? (
                      <span className="text-xs bg-muted text-muted-foreground px-2 py-0.5 rounded-full">
                        {t('splitGroups.ownerBadge')}
                      </span>
                    ) : null}
                  </div>
                  {member.email && (
                    <p className="break-all text-xs text-muted-foreground">
                      {member.linked_user_id && <Link2 size={10} className="me-1 inline" aria-hidden />}
                      {member.email}
                    </p>
                  )}
                </div>
                {isOwner && canWrite && (
                  <Button variant="ghost" size="sm" onClick={() => openEditMember(member)}>
                    {t('common.edit')}
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      {/* Balances */}
      <SectionCard>
        <SectionHeader
          title={t('splitGroups.balances')}
          description={t('splitGroups.balancesHint')}
        />
        {balances && balances.lines.length > 0 ? (
          <ul className="divide-y divide-border">
            {balances.lines.map((line, idx) => {
              // Each line is the viewer's balance with one other member:
              // positive = they owe the viewer, negative = the viewer owes them.
              // Owner-side lines (see ownerSideLines) are the owner's instead.
              const positive = line.amount > 0
              const otherName = memberName_(line.member_id)
              const label = ownerSideLines
                ? positive
                  ? t('splitGroups.owesGroupOwner', { name: otherName })
                  : t('splitGroups.groupOwnerOwes', { name: otherName })
                : positive
                  ? t('splitGroups.owesYou', { name: otherName })
                  : t('splitGroups.youOwe', { name: otherName })
              return (
                <li
                  key={`${line.member_id}-${line.currency}-${idx}`}
                  className="flex flex-col items-start gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 break-words text-sm">{label}</div>
                  <div className="flex w-full flex-wrap items-center justify-between gap-2 sm:w-auto sm:shrink-0 sm:justify-end">
                    <span
                      className={`text-sm font-semibold tabular-nums ${
                        positive ? 'text-emerald-600' : 'text-rose-500'
                      }`}
                    >
                      {formatCurrency(Math.abs(line.amount), line.currency, locale)}
                    </span>
                    {(() => {
                      // Show "Acertar" if the viewer can act on this line:
                      // - Owner can act on any line
                      // - Linked member can only pay what they owe
                      //   (negative amount = they owe that member)
                      const canActLinked = !isOwner && !ownerSideLines && !positive
                      if (!isOwner && !canActLinked) return null
                      if (!canWrite) return null
                      return (
                        <Button
                          variant="outline"
                          size="sm"
                          onClick={() => {
                            if (!balances.self_member_id) return
                            if (positive) {
                              // Member owes the viewer → from = member, to = viewer
                              openSettleUp(line.member_id, balances.self_member_id, Math.abs(line.amount), line.currency)
                            } else {
                              // Viewer owes the member → from = viewer, to = member
                              openSettleUp(balances.self_member_id, line.member_id, Math.abs(line.amount), line.currency)
                            }
                          }}
                        >
                          {canActLinked ? t('splitGroups.payNow') : t('splitGroups.settleUp')}
                        </Button>
                      )
                    })()}
                  </div>
                </li>
              )
            })}
          </ul>
        ) : (
          <div className="text-center py-6 text-muted-foreground text-sm">
            {t('splitGroups.allSettled')}
          </div>
        )}
      </SectionCard>

      {/* Recent transactions */}
      <SectionCard>
        <SectionHeader
          title={t('splitGroups.recentTransactions')}
          description={t('splitGroups.recentTransactionsHint')}
          action={
            groupTxs && groupTxs.length > 0 ? (
              <Button
                variant="ghost"
                size="sm"
                className="gap-1 h-8 text-xs"
                onClick={() => navigate(`/transactions?group_id=${groupId}`)}
              >
                {t('splitGroups.viewAllTransactions')}
                <ArrowRight size={12} />
              </Button>
            ) : undefined
          }
        />
        {!groupTxs ? (
          <div className="p-4 space-y-2">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : groupTxs.length === 0 ? (
          <div className="text-center py-8 text-muted-foreground text-sm flex flex-col items-center gap-2">
            <Receipt size={20} className="opacity-50" />
            {t('splitGroups.noTransactions')}
          </div>
        ) : (
          <ul className="divide-y divide-border">
            {groupTxs.slice(0, 8).map((tx) => (
              <li
                key={tx.id}
                className="flex items-center gap-3 px-4 py-3 hover:bg-muted cursor-pointer transition-colors"
                onClick={() => navigate(`/transactions?group_id=${groupId}&highlight=${tx.id}`)}
              >
                <CategoryIcon
                  icon={tx.category?.icon}
                  color={tx.category?.color}
                  size="md"
                />
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-foreground truncate">
                    {tx.description}
                  </p>
                  <p className="text-xs text-muted-foreground">
                    {new Date(tx.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                    {tx.category?.name ? ` · ${tx.category.name}` : ''}
                    {tx.splits && tx.splits.length > 0
                      ? ` · ${t('splitGroups.splitWays', { count: tx.splits.length })}`
                      : ''}
                  </p>
                </div>
                <span
                  className={`text-sm font-semibold tabular-nums ms-3 ${
                    tx.type === 'debit' ? 'text-rose-500' : 'text-emerald-600'
                  }`}
                >
                  {formatCurrency(Number(tx.amount), tx.currency, locale)}
                </span>
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      {/* Settlements */}
      <SectionCard>
        <SectionHeader
          title={t('splitGroups.settlements')}
          action={
            isOwner && canWrite ? (
              <Button
                size="sm"
                variant="outline"
                className="gap-1.5 h-8"
                onClick={() => openSettleUp()}
              >
                {t('splitGroups.recordSettlement')}
              </Button>
            ) : undefined
          }
        />
        {settlements && settlements.length > 0 ? (
          <ul className="divide-y divide-border">
            {settlements.map((s: GroupSettlement) => (
              <li key={s.id} className="flex flex-col items-start gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="flex-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-1.5 text-sm">
                    <span className="font-medium">{memberName_(s.from_member_id)}</span>
                    <ArrowRight size={12} className="text-muted-foreground" />
                    <span className="font-medium">{memberName_(s.to_member_id)}</span>
                  </div>
                  <p className="text-xs text-muted-foreground mt-0.5">
                    {new Date(s.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                    {s.notes ? ` · ${s.notes}` : ''}
                  </p>
                </div>
                <div className="flex w-full flex-wrap items-center justify-between gap-2 sm:w-auto sm:shrink-0 sm:justify-end">
                  <span className="text-sm font-semibold tabular-nums">
                    {formatCurrency(s.amount, s.currency, locale)}
                  </span>
                  {canWrite && viewerMember && s.to_member_id === viewerMember.id && (
                    <Hint label={t('splitGroups.linkReceived')}>
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => setLinkingSettlement(s)}
                        aria-label={t('splitGroups.linkReceived')}
                      >
                        <Link2 size={14} />
                      </Button>
                    </Hint>
                  )}
                  {isOwner && canWrite && (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => deleteSettlementMutation.mutate(s.id)}
                      title={t('common.delete')}
                      aria-label={t('common.delete')}
                    >
                      <Trash2 size={14} />
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <div className="text-center py-6 text-muted-foreground text-sm">
            {t('splitGroups.noSettlements')}
          </div>
        )}
      </SectionCard>
      </div>

      <SettlementReceiverLinkDialog
        groupId={groupId}
        settlement={linkingSettlement}
        onClose={() => setLinkingSettlement(null)}
      />

      {/* Member dialog */}
      <Dialog open={memberDialogOpen} onOpenChange={setMemberDialogOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>
              {editingMember ? t('splitGroups.editMember') : t('splitGroups.addMember')}
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <MemberForm
              name={memberName}
              onChangeName={setMemberName}
              email={memberEmail}
              onChangeEmail={setMemberEmail}
              linkedUserId={memberLinkedUserId}
              onChangeLinkedUserId={setMemberLinkedUserId}
            />
          </div>
          <DialogFooter className={editingMember ? 'flex justify-between sm:justify-between' : ''}>
            {editingMember && (
              <Button
                variant="destructive"
                onClick={() => deleteMemberMutation.mutate(editingMember.id)}
                disabled={deleteMemberMutation.isPending}
              >
                <Trash2 size={14} className="me-1" />
                {t('common.delete')}
              </Button>
            )}
            <div className="flex gap-2">
              <Button variant="outline" onClick={() => setMemberDialogOpen(false)}>
                {t('common.cancel')}
              </Button>
              <Button
                onClick={saveMember}
                disabled={!memberName.trim() || memberMutation.isPending}
              >
                {t('common.save')}
              </Button>
            </div>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Settle dialog */}
      <Dialog open={settleOpen} onOpenChange={setSettleOpen}>
        <DialogContent className="sm:max-w-md max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{t('splitGroups.recordSettlement')}</DialogTitle>
          </DialogHeader>
          {(() => {
            const myMemberId = viewerMember?.id ?? null
            const viewerIsPayer = !!myMemberId && settleFrom === myMemberId
            return (
          <div className="space-y-4 min-w-0">
            <div className="space-y-2">
              <Label htmlFor="settlement-from">{t('splitGroups.from')}</Label>
              <select
                id="settlement-from"
                className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card"
                value={settleFrom}
                onChange={(e) => {
                  setSettleFrom(e.target.value)
                  // Reset the ledger-side options: only meaningful
                  // when the viewer is the payer.
                  setSettleTxMode('none')
                  setSettleAccountId('')
                  setSettlePickedTx(null)
                  setSettleTxSearch('')
                }}
              >
                <option value="">{t('splitGroups.selectMember')}</option>
                {group.members.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-2">
              <Label htmlFor="settlement-to">{t('splitGroups.to')}</Label>
              <select
                id="settlement-to"
                className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card"
                value={settleTo}
                onChange={(e) => {
                  setSettleTo(e.target.value)
                  setSettleTxMode('none')
                  setSettlePickedTx(null)
                  setSettleTxSearch('')
                }}
              >
                <option value="">{t('splitGroups.selectMember')}</option>
                {group.members.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
            </div>
            {/* Transaction action — placed right after the members so
                the payer can decide upfront whether a real transaction
                will back this settlement. When linking an existing
                transaction, the amount/currency/date below mirror that
                transaction and lock so the two records can't disagree. */}
            {(viewerIsPayer || settleAsReceiver) && (
                <div className="space-y-2">
                  <Label htmlFor="settlement-transaction">{t('splitGroups.txAction')}</Label>
                  <select
                    id="settlement-transaction"
                    className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card"
                    value={settleTxMode}
                    onChange={(e) => {
                      setSettleTxMode(e.target.value as 'none' | 'create' | 'existing')
                      setSettleAccountId('')
                      setSettlePickedTx(null)
                      setSettleTxSearch('')
                    }}
                  >
                    <option value="none">{t('splitGroups.txActionNone')}</option>
                    <option value="create">{t('splitGroups.txActionCreate')}</option>
                    <option value="existing">{t('splitGroups.txActionExisting')}</option>
                  </select>
                  {settleTxMode === 'create' && (
                    <div className="space-y-1">
                      <select
                        aria-label={t('splitGroups.selectAccount')}
                        className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card"
                        value={settleAccountId}
                        onChange={(e) => setSettleAccountId(e.target.value)}
                      >
                        <option value="">{t('splitGroups.selectAccount')}</option>
                        {sortAccountsByDisplayName(
                          // The credit lands on the receiver's own account;
                          // a shared workspace also lists other members'.
                          (accountsList ?? []).filter((a) => !settleAsReceiver || a.user_id === user?.id),
                        ).map((a) => (
                          <option key={a.id} value={a.id}>
                            {getAccountName(a)}
                          </option>
                        ))}
                      </select>
                      <p className="text-xs text-muted-foreground">
                        {t(settleAsReceiver ? 'splitGroups.affectAccountHintReceiver' : 'splitGroups.affectAccountHint')}
                      </p>
                    </div>
                  )}
                  {settleTxMode === 'existing' && (
                    <div className="space-y-1.5">
                      <Input
                        type="text"
                        value={settleTxSearch}
                        onChange={(e) => setSettleTxSearch(e.target.value)}
                        placeholder={t('splitGroups.searchTransaction')}
                      />
                      <div className="max-h-44 overflow-y-auto rounded-md border border-border divide-y divide-border">
                        {settleTxChoices.length === 0 ? (
                          <p className="text-xs text-muted-foreground px-3 py-4 text-center">
                            {t('splitGroups.noTransactions')}
                          </p>
                        ) : (
                          settleTxChoices.map((tx) => {
                            const picked = settlePickedTx?.id === tx.id
                            const linkable = linkableAmount(tx)
                            return (
                              <button
                                key={tx.id}
                                type="button"
                                onClick={() => {
                                  // Picking an existing transaction *as* the
                                  // settlement: align amount, currency and
                                  // date so the two records can't disagree.
                                  // Only what paybacks leave is still free.
                                  setSettlePickedTx(tx)
                                  setSettleAmount(formatAmountInput(linkable, settleNotation.locale, 2, 2))
                                  setSettleCurrency(tx.currency)
                                  setSettleDate(tx.date)
                                }}
                                className={`w-full text-start px-3 py-2 text-sm flex items-center justify-between gap-3 ${
                                  picked ? 'bg-primary/10' : 'hover:bg-muted/50'
                                }`}
                              >
                                <span className="min-w-0 truncate">
                                  <span className="text-muted-foreground">{tx.date}</span> ·{' '}
                                  {tx.description}
                                </span>
                                <span className="shrink-0 tabular-nums text-muted-foreground">
                                  {linkable === Number(tx.amount)
                                    ? tx.amount
                                    : `${linkable} / ${tx.amount}`}{' '}
                                  {tx.currency}
                                </span>
                              </button>
                            )
                          })
                        )}
                      </div>
                      {settleAsReceiver && (
                        <p className="text-xs text-muted-foreground">
                          {t('splitGroups.linkableHint')}
                        </p>
                      )}
                      {settlePickedTx && (
                        <p className="text-xs text-muted-foreground truncate">
                          {t('splitGroups.selectedTransaction')}: {settlePickedTx.date} ·{' '}
                          {settlePickedTx.description}
                        </p>
                      )}
                    </div>
                  )}
                </div>
            )}
            <div className="grid grid-cols-3 gap-3">
              <div className="space-y-2 col-span-2">
                <Label>{t('splitGroups.amount')}</Label>
                <Input
                  inputMode="decimal"
                  value={settleAmount}
                  onChange={(e) => setSettleAmount(e.target.value)}
                  aria-label={t('splitGroups.amount')}
                  aria-invalid={settleUnreadable || undefined}
                  aria-describedby={settleUnreadable ? 'settle-amount-error' : undefined}
                  // One transfer can pay back for several people.
                  disabled={settleTxMode === 'existing' && !settleAsReceiver}
                />
                {settleUnreadable && (
                  <p id="settle-amount-error" role="alert" className="text-xs text-destructive">
                    {t('common.invalidAmount', { example: formatAmountInput(1234.56, settleNotation.locale, 2, 2) })}
                  </p>
                )}
              </div>
              <div className="space-y-2">
                <Label>{t('splitGroups.currency')}</Label>
                <Input
                  value={settleCurrency}
                  maxLength={3}
                  onChange={(e) => setSettleCurrency(e.target.value.toUpperCase())}
                  disabled={settleTxMode === 'existing'}
                />
              </div>
            </div>
            <div className="space-y-2">
              <Label>{t('splitGroups.date')}</Label>
              <DatePickerInput
                value={settleDate}
                onChange={setSettleDate}
                className="w-full justify-start"
                disabled={settleTxMode === 'existing'}
              />
            </div>
            <div className="space-y-2">
              <Label>{t('splitGroups.notes')}</Label>
              <textarea
                className="w-full border border-input rounded-md px-3 py-2 text-sm bg-card resize-none"
                rows={2}
                value={settleNotes}
                onChange={(e) => setSettleNotes(e.target.value)}
              />
            </div>
          </div>
            )
          })()}
          <DialogFooter>
            <Button variant="outline" onClick={() => setSettleOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={saveSettlement}
              disabled={
                !settleFrom ||
                !settleTo ||
                settleFrom === settleTo ||
                settleRead === null ||
                (settleTxMode === 'create' && !settleAccountId) ||
                (settleTxMode === 'existing' && !settlePickedTx) ||
                settlementMutation.isPending
              }
            >
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
