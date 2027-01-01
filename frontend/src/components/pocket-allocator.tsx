import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Eye, EyeClosed, Search } from 'lucide-react'
import { differenceInCalendarDays, parseISO } from 'date-fns'
import { goals as goalsApi } from '@/lib/api'
import { formatAmountInput, formatCurrency } from '@/lib/format'
import {
  pocketAvailable,
  readPocketAllocationInput,
  sumPocketAmounts,
  withdrawalCap,
} from '@/lib/pocket-allocation-utils'
import { todayInTimezone } from '@/lib/date-utils'
import { useHasModule } from '@/contexts/workspace-context'
import {
  useDisplayLocale,
  useDisplayLocaleFailed,
  useDisplayLocaleSettled,
} from '@/hooks/use-display-locale'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import type { Goal, GoalAllocation, GoalAllocationInput } from '@/types'

const EMPTY_ORIGINAL_ALLOCATIONS: Pick<GoalAllocation, 'goal_id' | 'amount'>[] = []

function buildDraftInputs(
  items: GoalAllocationInput[],
  locale: string,
): Record<string, string> {
  const result: Record<string, string> = {}
  for (const item of items) {
    if (item.amount > 0) {
      result[item.goal_id] = formatAmountInput(item.amount, locale)
    }
  }
  return result
}

function GoalStatus({ status }: { status: Goal['on_track'] }) {
  const { t } = useTranslation()
  if (!status) return null
  const translationKeys: Record<NonNullable<Goal['on_track']>, string> = {
    ahead: 'goals.onTrackAhead',
    on_track: 'goals.onTrackOnTrack',
    behind: 'goals.onTrackBehind',
    overdue: 'goals.onTrackOverdue',
    achieved: 'goals.onTrackAchieved',
  }
  return (
    <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground">
      {t(translationKeys[status])}
    </span>
  )
}

function GoalTiming({
  goal,
  maskValue,
}: {
  goal: Goal
  maskValue: (text: string) => string
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const timeZone = useEffectiveTimezone()
  const days = goal.target_date
    ? differenceInCalendarDays(parseISO(goal.target_date), parseISO(todayInTimezone(timeZone)))
    : null

  return (
    <span className="inline-flex flex-wrap justify-end gap-x-2">
      {goal.monthly_contribution != null && goal.monthly_contribution > 0 && (
        <span>
          {maskValue(formatCurrency(goal.monthly_contribution, goal.currency, locale))}{t('goals.perMonth')}
        </span>
      )}
      {days !== null ? (
        <span className={days < 0 ? 'text-rose-500' : undefined}>
          {days >= 0
            ? t('goals.daysRemaining', { count: days })
            : t('goals.daysOverdue', { count: Math.abs(days) })}
        </span>
      ) : (
        <span>{t('goals.noTargetDate')}</span>
      )}
    </span>
  )
}

export function PocketAllocator({
  accountId,
  transactionType,
  transactionAmount,
  transactionStatus,
  isIgnored = false,
  hideAmounts,
  value,
  originalAllocations = EMPTY_ORIGINAL_ALLOCATIONS,
  onChange,
}: {
  accountId: string
  transactionType: 'debit' | 'credit'
  transactionAmount: number
  transactionStatus: 'posted' | 'pending'
  isIgnored?: boolean
  /** Optional parent override for inline summary masking (e.g. TransactionDialog reveal toggle). */
  hideAmounts?: boolean
  value: GoalAllocationInput[]
  originalAllocations?: Pick<GoalAllocation, 'goal_id' | 'amount'>[]
  onChange: (value: GoalAllocationInput[]) => void
}) {
  const { t } = useTranslation()
  const goalsEnabled = useHasModule()('goals')
  const { privacyMode, MASK } = usePrivacyMode()
  const locale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const localeFailed = useDisplayLocaleFailed()
  const localeGuessed = localeFailed || !localeSettled
  const originalAmounts = useMemo(
    () => new Map(originalAllocations.map(item => [item.goal_id, Number(item.amount)])),
    [originalAllocations],
  )
  const [dialogOpen, setDialogOpen] = useState(false)
  const [draftInputs, setDraftInputs] = useState<Record<string, string>>({})
  const [search, setSearch] = useState('')
  const [revealAmounts, setRevealAmounts] = useState(false)
  const privacyKey = `${privacyMode}:${String(hideAmounts)}`
  const [prevPrivacyKey, setPrevPrivacyKey] = useState(privacyKey)
  if (prevPrivacyKey !== privacyKey) {
    setPrevPrivacyKey(privacyKey)
    setRevealAmounts(false)
  }

  const { data: allGoals } = useQuery({
    queryKey: ['goals', 'pocket-allocator'],
    queryFn: () => goalsApi.list(),
    enabled: goalsEnabled && !!accountId,
  })
  const existingIds = useMemo(
    () => new Set([...value, ...originalAllocations].map(item => item.goal_id)),
    [value, originalAllocations],
  )
  const pockets = useMemo(
    () => (allGoals ?? []).filter(goal => {
      if (goal.tracking_type !== 'pocket' || goal.account_id !== accountId) return false
      if (existingIds.has(goal.id)) return true
      if (transactionType === 'credit') return goal.status === 'active'
      return goal.status !== 'archived' && goal.current_amount > 0
    }),
    [accountId, allGoals, existingIds, transactionType],
  )
  const filteredPockets = useMemo(() => {
    const normalizedSearch = search.trim().toLocaleLowerCase(locale)
    if (!normalizedSearch) return pockets
    return pockets.filter(goal => goal.name.toLocaleLowerCase(locale).includes(normalizedSearch))
  }, [locale, pockets, search])

  const parsedEntries = useMemo(() => {
    const entries = new Map<string, ReturnType<typeof readPocketAllocationInput>>()
    for (const [goalId, raw] of Object.entries(draftInputs)) {
      entries.set(goalId, readPocketAllocationInput(raw, locale, localeGuessed))
    }
    return entries
  }, [draftInputs, locale, localeGuessed])

  const draft = useMemo(() => {
    const items: GoalAllocationInput[] = []
    for (const [goalId, reading] of parsedEntries) {
      if (reading.kind === 'valid') {
        items.push({ goal_id: goalId, amount: reading.amount })
      }
    }
    return items
  }, [parsedEntries])

  if (!goalsEnabled || !accountId || pockets.length === 0) return null

  const absTransactionAmount = Math.abs(transactionAmount)
  const total = sumPocketAmounts(value.map(item => item.amount))
  const remainingDelta = pocketAvailable(absTransactionAmount, total)
  const remaining = Math.max(0, remainingDelta)
  const totalExceedsTransaction = remainingDelta < 0
  const draftTotal = sumPocketAmounts(draft.map(item => item.amount))
  const draftRemainingDelta = pocketAvailable(absTransactionAmount, draftTotal)
  const draftRemaining = Math.max(0, draftRemainingDelta)
  const disabled = isIgnored || transactionStatus !== 'posted' || transactionAmount <= 0
  const draftExceedsTransaction = draftRemainingDelta < 0
  const maxAllocationForGoal = (goal: Goal) => disabled
    ? 0
    : transactionType === 'debit'
      ? withdrawalCap(goal.current_amount, originalAmounts.get(goal.id) ?? 0, transactionAmount)
      : absTransactionAmount
  const draftExceedsPocket = transactionType === 'debit' && draft.some(item => {
    const goal = pockets.find(candidate => candidate.id === item.goal_id)
    return goal != null && pocketAvailable(maxAllocationForGoal(goal), item.amount) < 0
  })
  const draftHasPrecisionError = [...parsedEntries.values()].some(
    reading => reading.kind === 'invalid_precision',
  )
  const draftHasInvalidNumber = [...parsedEntries.values()].some(
    reading => reading.kind === 'invalid_number',
  )
  const hasSavedAmounts = originalAllocations.some(item => Math.abs(Number(item.amount)) > 0)
  // Saved transaction amounts stay masked until revealed, while newly typed
  // drafts remain readable. Stored Pocket balances, targets and monthly
  // contributions stay masked in privacy mode unless the parent already
  // revealed amounts (hideAmounts === false) or the user reveals them here.
  const shouldMaskDrafts = hideAmounts !== undefined ? hideAmounts : (privacyMode && hasSavedAmounts)
  const shouldMaskStoredDetails = hideAmounts !== undefined ? hideAmounts : privacyMode
  const hideSummaryTotals = shouldMaskDrafts
  const hideDraftTotals = shouldMaskDrafts && !revealAmounts
  const hideSavedInputs = hasSavedAmounts && hideDraftTotals
  const hideStoredDetails = shouldMaskStoredDetails && !revealAmounts
  const showRevealToggle = shouldMaskDrafts || shouldMaskStoredDetails
  const maskDraftTotals = (text: string) => (hideDraftTotals ? MASK : text)
  const maskStoredDetails = (text: string) => (hideStoredDetails ? MASK : text)
  const draftIsInvalid = !localeSettled
    || hideSavedInputs
    || (disabled && (draft.length > 0 || draftHasPrecisionError || draftHasInvalidNumber))
    || draftHasPrecisionError
    || draftHasInvalidNumber
    || draftExceedsTransaction
    || draftExceedsPocket
  const selectedPockets = pockets.filter(goal => value.some(item => item.goal_id === goal.id))
  const allocationHint = isIgnored
    ? 'goals.ignoredHint'
    : transactionStatus !== 'posted'
      ? 'goals.postedOnlyHint'
      : transactionType === 'credit' ? 'goals.depositHint' : 'goals.withdrawalHint'

  const closeDialog = () => {
    setDraftInputs(buildDraftInputs(value, locale))
    setRevealAmounts(false)
    setDialogOpen(false)
  }

  const handleDialogOpenChange = (open: boolean) => {
    if (open) {
      if (!localeSettled) return
      setDraftInputs(buildDraftInputs(value, locale))
      setSearch('')
      setRevealAmounts(false)
      setDialogOpen(true)
      return
    }
    closeDialog()
  }

  const setAmount = (goalId: string, raw: string) => {
    if (!localeSettled) return
    setDraftInputs(prev => {
      const next = { ...prev }
      if (raw === '') {
        delete next[goalId]
      } else {
        next[goalId] = raw
      }
      return next
    })
  }

  const applyDraft = () => {
    if (draftIsInvalid) return
    onChange(draft)
    setRevealAmounts(false)
    setDialogOpen(false)
  }

  const currency = pockets[0]?.currency
  const amountPlaceholder = formatAmountInput(0, locale, 2, 2)
  const exampleAmount = formatAmountInput(1234.56, locale, 2, 2)

  return (
    <Dialog open={dialogOpen} onOpenChange={handleDialogOpenChange}>
      <section className="rounded-lg border border-border bg-muted/25 p-3">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
              <p className="text-sm font-medium text-foreground">{t('goals.transactionAllocation')}</p>
              {value.length > 0 && (
                <span className="text-xs tabular-nums text-muted-foreground">
                  {t('goals.selectedPockets', { count: value.length })}
                </span>
              )}
            </div>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {t(allocationHint)}
            </p>
            {selectedPockets.length > 0 && (
              <p className="mt-1 truncate text-xs text-muted-foreground">
                {selectedPockets.slice(0, 2).map(goal => goal.name).join(', ')}
                {selectedPockets.length > 2
                  ? ` ${t('goals.morePockets', { count: selectedPockets.length - 2 })}`
                  : ''}
              </p>
            )}
          </div>

          <div className="flex shrink-0 items-center justify-between gap-3 sm:justify-end">
            <div className="text-right text-xs tabular-nums text-muted-foreground">
              <div>
                {t('goals.allocated')}:{' '}
                {hideSummaryTotals ? MASK : formatCurrency(total, currency, locale)}
              </div>
              <div>
                {t('goals.remaining')}:{' '}
                {hideSummaryTotals ? MASK : formatCurrency(remaining, currency, locale)}
              </div>
            </div>
            <DialogTrigger asChild>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!localeSettled || (disabled && value.length === 0)}
              >
                {t(value.length > 0 ? 'goals.editPockets' : 'goals.choosePockets')}
              </Button>
            </DialogTrigger>
          </div>
        </div>

        {totalExceedsTransaction && (
          <p className="mt-2 text-xs text-destructive">{t('goals.allocationExceedsTransaction')}</p>
        )}

        <DialogContent className="flex h-[min(50rem,calc(100dvh-2rem))] grid-rows-none flex-col gap-0 overflow-hidden p-0 sm:max-w-4xl">
          <DialogHeader className="border-b border-border px-5 py-4 pr-12 sm:px-6">
            <DialogTitle>{t('goals.transactionAllocation')}</DialogTitle>
            <DialogDescription>
              {t(allocationHint)}
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-3 border-b border-border px-5 py-4 sm:px-6">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
              <div className="relative flex-1">
                <Search
                  aria-hidden="true"
                  className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
                />
                <Input
                  type="search"
                  value={search}
                  onChange={event => setSearch(event.target.value)}
                  placeholder={t('goals.searchPockets')}
                  aria-label={t('goals.searchPockets')}
                  className="pl-9"
                />
              </div>
              {showRevealToggle && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="shrink-0 gap-1.5"
                  onClick={() => setRevealAmounts(prev => !prev)}
                >
                  {revealAmounts ? <EyeClosed className="size-4" aria-hidden="true" /> : <Eye className="size-4" aria-hidden="true" />}
                  {t(revealAmounts ? 'privacy.hide' : 'privacy.show')}
                </Button>
              )}
            </div>
            <div className="grid grid-cols-2 divide-x divide-border rounded-lg border border-border bg-muted/25">
              <div className="px-4 py-3">
                <div className="text-xs text-muted-foreground">{t('goals.allocated')}</div>
                <div className="mt-0.5 text-lg font-semibold tabular-nums">
                  {maskDraftTotals(formatCurrency(draftTotal, currency, locale))}
                </div>
              </div>
              <div className="px-4 py-3">
                <div className="text-xs text-muted-foreground">{t('goals.remaining')}</div>
                <div className="mt-0.5 text-lg font-semibold tabular-nums">
                  {maskDraftTotals(formatCurrency(draftRemaining, currency, locale))}
                </div>
              </div>
            </div>
            {hideSavedInputs && (
              <p className="text-xs text-muted-foreground">{t('goals.privacyHiddenHint')}</p>
            )}
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto px-5 py-3 sm:px-6">
            {filteredPockets.length === 0 ? (
              <p className="py-10 text-center text-sm text-muted-foreground">
                {t('goals.noPocketsFound')}
              </p>
            ) : (
              <div className="divide-y divide-border rounded-lg border border-border">
                {filteredPockets.map(goal => {
                  const rawValue = draftInputs[goal.id] ?? ''
                  const reading = parsedEntries.get(goal.id)
                  const assigned = reading?.kind === 'valid' ? reading.amount : 0
                  const maxForGoal = maxAllocationForGoal(goal)
                  const rowInvalid = reading?.kind === 'invalid_precision'
                    || reading?.kind === 'invalid_number'
                    || pocketAvailable(maxForGoal, assigned) < 0
                  return (
                    <div
                      key={goal.id}
                      className="grid gap-3 p-3 sm:grid-cols-[minmax(0,1fr)_9rem] sm:items-center sm:p-4"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center justify-between gap-3">
                          <div className="flex min-w-0 items-center gap-2">
                            <div className="truncate text-sm font-semibold text-foreground">{goal.name}</div>
                            <GoalStatus status={goal.on_track} />
                          </div>
                          <div className="shrink-0 text-xs font-semibold tabular-nums text-foreground">
                            {maskStoredDetails(`${goal.percentage.toFixed(0)}%`)}
                          </div>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs text-muted-foreground">
                          <span className="tabular-nums">
                            {maskStoredDetails(formatCurrency(goal.current_amount, goal.currency, locale))}
                            {' / '}
                            {maskStoredDetails(formatCurrency(goal.target_amount, goal.currency, locale))}
                          </span>
                          <GoalTiming goal={goal} maskValue={maskStoredDetails} />
                        </div>
                        <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full rounded-full bg-primary"
                            style={{
                              width: hideStoredDetails
                                ? '0%'
                                : `${Math.min(Math.max(goal.percentage, 0), 100)}%`,
                            }}
                          />
                        </div>
                      </div>
                      {hideSavedInputs ? (
                        <Input
                          aria-label={t('goals.allocationFor', { name: goal.name })}
                          type="text"
                          value={rawValue ? MASK : ''}
                          readOnly
                          tabIndex={-1}
                          className="bg-muted/40 text-muted-foreground cursor-default select-none"
                        />
                      ) : (
                        <Input
                          aria-label={t('goals.allocationFor', { name: goal.name })}
                          type="text"
                          inputMode="decimal"
                          placeholder={amountPlaceholder}
                          value={rawValue}
                          disabled={!localeSettled || (disabled && rawValue === '')}
                          aria-invalid={rowInvalid || undefined}
                          onChange={event => setAmount(goal.id, event.target.value)}
                        />
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </div>

          <div className="border-t border-border px-5 py-4 sm:px-6">
            {draftHasPrecisionError && (
              <p role="alert" className="mb-3 text-xs text-destructive">
                {t('goals.allocationMaxDecimals')}
              </p>
            )}
            {draftHasInvalidNumber && (
              <p role="alert" className="mb-3 text-xs text-destructive">
                {t('common.invalidAmount', { example: exampleAmount })}
              </p>
            )}
            {draftExceedsTransaction && (
              <p role="alert" className="mb-3 text-xs text-destructive">
                {t('goals.allocationExceedsTransaction')}
              </p>
            )}
            {draftExceedsPocket && (
              <p role="alert" className="mb-3 text-xs text-destructive">
                {t('goals.allocationExceedsPocket')}
              </p>
            )}
            <DialogFooter>
              <Button type="button" variant="outline" onClick={closeDialog}>
                {t('common.cancel')}
              </Button>
              <Button type="button" onClick={applyDraft} disabled={draftIsInvalid}>
                {t('goals.applyAllocation')}
              </Button>
            </DialogFooter>
          </div>
        </DialogContent>
      </section>
    </Dialog>
  )
}
