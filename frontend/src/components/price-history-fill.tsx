// Filling in a holding's values for the days before it was added (ADR 0080).
//
// One dialog serves every entry point: on a holding it lists that holding,
// on the Performance tab every holding whose gap the period reaches. Each
// row needs a market symbol: a market-priced holding has its own; any
// other (a synced one) gets a search on what its provider calls it, with
// the closest match picked and the user free to pick another.
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { isAxiosError } from 'axios'
import { History } from 'lucide-react'
import { assets, priceHistory } from '@/lib/api'
import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import type { HoldingGap, PriceHistoryFillResult } from '@/types'

const GAPS_KEY = ['price-history', 'gaps'] as const
// The day each market-priced holding was answered ``trades_disagree`` from in
// this session, with the symbol it was for: that symbol's prices before then
// don't match its trades, and the dialog has no other symbol to try, so a gap
// ending before that day has nothing left to fill while it keeps the symbol.
const DISAGREE_KEY = ['price-history', 'trades-disagree'] as const
type CheckedFrom = Record<string, { day: string; symbol: string }>

// Symbol searches a dialog runs at once. The instance allows a few market
// calls a second for everyone (market_data_guard), so a dialog with many
// synced holdings searches them in turn instead of all when it opens.
const SEARCHES_AT_ONCE = 2

function usePriceHistoryGaps() {
  return useQuery({ queryKey: GAPS_KEY, queryFn: () => priceHistory.gaps() }).data
}

function useCheckedFrom(): CheckedFrom {
  const queryClient = useQueryClient()
  return useQuery({
    queryKey: DISAGREE_KEY,
    // Kept only in the cache: fetching it again keeps what it holds.
    queryFn: () => queryClient.getQueryData<CheckedFrom>(DISAGREE_KEY) ?? {},
    initialData: {},
    staleTime: Infinity,
    gcTime: Infinity,
  }).data
}

/** Whether a fill with the holding's own symbol would only repeat ``trades_disagree``. */
function cannotFill(gap: HoldingGap, checkedFrom: CheckedFrom) {
  const answer = checkedFrom[gap.asset_id]
  // Linked to another symbol since, the holding has an answer for none.
  return !!gap.symbol && !!answer && answer.symbol === gap.symbol && gap.end < answer.day
}

function refreshValueViews(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: GAPS_KEY })
  // Everything that reads a holding's values: its charts, net worth, reports, goals.
  for (const key of ['asset-values', 'asset-trend', 'portfolio-trend', 'asset-performance', 'assets', 'dashboard', 'reports', 'goals']) {
    queryClient.invalidateQueries({ queryKey: [key] })
  }
}

function formatDay(day: string, dateLocale: string, addDays = 0) {
  const parsed = new Date(day + 'T00:00:00')
  parsed.setDate(parsed.getDate() + addDays)
  return parsed.toLocaleDateString(dateLocale, { day: 'numeric', month: 'short', year: 'numeric' })
}

/** Under a holding's value chart: its gap, and its filled-in values. */
export function HoldingPriceHistory({ assetId, canWrite, dateLocale }: {
  assetId: string
  canWrite: boolean
  dateLocale: string
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const data = usePriceHistoryGaps()
  const checkedFrom = useCheckedFrom()
  const [open, setOpen] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const remove = useMutation({
    mutationFn: () => priceHistory.remove(assetId),
    onSuccess: () => {
      setConfirmRemove(false)
      refreshValueViews(queryClient)
      toast.success(t('assets.priceHistoryRemoved'))
    },
    onError: () => toast.error(t('assets.priceHistoryRemoveError')),
  })
  if (!data) return null
  const gap = data.gaps.find((g) => g.asset_id === assetId)
  const hasFilled = data.filled_asset_ids.includes(assetId)
  const blocked = !!gap && cannotFill(gap, checkedFrom)
  // An open dialog stays while its answers are read, even once a fill took
  // the gap away (it keeps the rows it opened with).
  const dialog = (
    <PriceHistoryFillDialog gaps={gap ? [gap] : []} open={open} onOpenChange={setOpen} dateLocale={dateLocale} />
  )
  if (!gap && !hasFilled && !open) return null

  // The dialog keeps its place in the tree whether the notice shows or not,
  // so its answers are not lost when the notice goes.
  return (
    <>
      {(gap || hasFilled) && (
        <div data-testid="holding-price-history" className="flex flex-wrap items-center gap-2 rounded-lg border border-border px-3 py-2">
          <History size={14} className="shrink-0 text-muted-foreground" aria-hidden />
          <p className="min-w-0 flex-1 basis-48 text-xs text-muted-foreground">
            {gap
              ? t(blocked ? 'assets.priceHistoryGapTradesDisagree' : 'assets.priceHistoryGap', {
                  date: formatDay(gap.end, dateLocale, 1),
                })
              : t('assets.priceHistoryFilled')}
          </p>
          {canWrite && gap && !blocked && (
            <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => setOpen(true)}>
              {t('assets.priceHistoryFill')}
            </Button>
          )}
          {canWrite && hasFilled && (
            <Button
              size="sm"
              variant="ghost"
              className="h-7 text-xs"
              onClick={() => setConfirmRemove(true)}
            >
              {t('assets.priceHistoryRemove')}
            </Button>
          )}
          <DeleteConfirmationDialog
            open={confirmRemove}
            title={t('assets.priceHistoryRemove')}
            description={t('assets.priceHistoryRemoveConfirm')}
            isPending={remove.isPending}
            onClose={() => setConfirmRemove(false)}
            onConfirm={() => remove.mutate()}
          />
        </div>
      )}
      {dialog}
    </>
  )
}

/** On the Performance tab: the holdings whose gap the period reaches into. */
export function PerformancePriceHistoryNotice({ periodStart, assetIds, canWrite, dateLocale }: {
  periodStart: string
  /** The holdings the Performance chart is drawn from. */
  assetIds: string[]
  canWrite: boolean
  dateLocale: string
}) {
  const { t } = useTranslation()
  const data = usePriceHistoryGaps()
  const checkedFrom = useCheckedFrom()
  const [open, setOpen] = useState(false)
  // A holding already filled keeps any later gap on its own page: the one
  // left after a fill is often where the market's history begins.
  const gaps = useMemo(() => {
    const inView = new Set(assetIds)
    return (data?.gaps ?? []).filter(
      (g) => inView.has(g.asset_id) && g.end >= periodStart && !g.has_filled_values && !cannotFill(g, checkedFrom),
    )
  }, [data, periodStart, assetIds, checkedFrom])
  const dialog = <PriceHistoryFillDialog gaps={gaps} open={open} onOpenChange={setOpen} dateLocale={dateLocale} />
  // An open dialog stays while its answers are read, even once a fill took
  // the last gap away (it keeps the rows it opened with).
  if (gaps.length === 0 && !open) return null
  // The dialog keeps its place in the tree whether the notice shows or not.
  return (
    <>
      {gaps.length > 0 && (
        <div data-testid="performance-price-history" className="flex flex-wrap items-center gap-3 border-t border-border px-4 py-3 sm:px-6">
          <p className="min-w-0 flex-1 basis-64 text-xs leading-relaxed text-muted-foreground">
            {t('assets.priceHistoryPerformanceHint', { count: gaps.length })}
          </p>
          {canWrite && (
            <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
              {t('assets.priceHistoryFillAll')}
            </Button>
          )}
        </div>
      )}
      {dialog}
    </>
  )
}

function statusText(t: (key: string, options?: Record<string, unknown>) => string, result: PriceHistoryFillResult, dateLocale: string) {
  switch (result.status) {
    case 'filled':
      return t('assets.priceHistoryResultFilled', { count: result.filled })
    case 'trades_disagree':
      return t('assets.priceHistoryResultTradesDisagree', { date: formatDay(result.checked_from ?? '', dateLocale) })
    case 'no_gap':
      return t('assets.priceHistoryResultNoGap')
    case 'currency_mismatch':
      return t('assets.priceHistoryResultCurrency')
    case 'mismatch':
      return t('assets.priceHistoryResultMismatch')
    case 'split_missing':
      return t('assets.priceHistoryResultSplitMissing')
    case 'adjusted_units':
      return t('assets.priceHistoryResultAdjustedUnits')
    default:
      return t('assets.priceHistoryResultNoData')
  }
}

// A fill's answer, with the symbol it was given for.
type RowResult = (PriceHistoryFillResult & { symbol: string }) | { error: 'request' | 'no_symbol' | 'rate_limited' }

function PriceHistoryFillDialog({ gaps: currentGaps, open, onOpenChange, dateLocale }: {
  gaps: HoldingGap[]
  open: boolean
  onOpenChange: (open: boolean) => void
  dateLocale: string
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [symbols, setSymbols] = useState<Record<string, string>>({})
  const [results, setResults] = useState<Record<string, RowResult>>({})
  const [running, setRunning] = useState(false)
  // While a fill runs: the rows it started with, and the one being filled.
  const [batch, setBatch] = useState<string[]>([])
  const [filling, setFilling] = useState<string | null>(null)
  // The rows whose search has answered at least once (their turn is over),
  // and whether each row's current search has answered.
  const [searched, setSearched] = useState<ReadonlySet<string>>(new Set())
  const [settled, setSettled] = useState<Record<string, boolean>>({})
  const rowRefs = useRef(new Map<string, HTMLDivElement>())
  // The rows stay as they were when the dialog opened: a fill refreshes the
  // gaps, and a filled holding's row keeps its result until the dialog closes.
  const [gaps, setGaps] = useState(currentGaps)

  useEffect(() => {
    if (open) {
      setGaps(currentGaps)
    } else {
      setResults({})
      setSymbols({})
      setSearched(new Set())
      setSettled({})
    }
    // Only when the dialog opens or closes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  const chosen = (gap: HoldingGap) => gap.symbol ?? symbols[gap.asset_id] ?? ''
  // One stable setter per holding, so a picker reports only real changes.
  const pickSymbol = useMemo(() => {
    const setters = new Map<string, (symbol: string) => void>()
    return (assetId: string) => {
      let setter = setters.get(assetId)
      if (!setter) {
        setter = (symbol: string) => setSymbols((prev) => (prev[assetId] === symbol ? prev : { ...prev, [assetId]: symbol }))
        setters.set(assetId, setter)
      }
      return setter
    }
  }, [])
  const reportSettled = useMemo(() => {
    const setters = new Map<string, (value: boolean) => void>()
    return (assetId: string) => {
      let setter = setters.get(assetId)
      if (!setter) {
        setter = (value: boolean) => {
          setSettled((prev) => (prev[assetId] === value ? prev : { ...prev, [assetId]: value }))
          if (value) setSearched((prev) => (prev.has(assetId) ? prev : new Set(prev).add(assetId)))
        }
        setters.set(assetId, setter)
      }
      return setter
    }
  }, [])
  const toSearch = gaps.filter((g) => !g.symbol)
  const waiting = toSearch.filter((g) => !searched.has(g.asset_id))
  const searchingNow = new Set(waiting.slice(0, SEARCHES_AT_ONCE).map((g) => g.asset_id))
  // Filled, or nothing left to fill (another tab got there first): done either way.
  const isDone = (result: RowResult | undefined) =>
    !!result && !('error' in result) && (result.status === 'filled' || result.status === 'no_gap')
  // A fill's answer is about the symbol it was given for: it stands while that
  // symbol is picked, and another pick has none until it is filled.
  const resultFor = (gap: HoldingGap): RowResult | undefined => {
    const result = results[gap.asset_id]
    return result && ('error' in result || result.symbol === chosen(gap)) ? result : undefined
  }
  // Filled as far as this symbol's prices agree with the trades: another fill
  // with it would only repeat that, while another symbol may be the right one.
  const pending = gaps.filter((g) => {
    const result = resultFor(g)
    return !isDone(result) && !(result && !('error' in result) && result.status === 'trades_disagree')
  })
  // Fill waits for every row still to fill to have its current answer, a new
  // search typed in after the first included. A row whose search found
  // nothing does not hold up the others: it is reported on its own.
  const searchesRunning = pending.some((g) => !g.symbol && settled[g.asset_id] !== true)

  async function fillAll() {
    setRunning(true)
    setBatch(pending.map((g) => g.asset_id))
    let filledAny = false
    let settledAny = false
    let failedAny = false
    for (const gap of pending) {
      setFilling(gap.asset_id)
      rowRefs.current.get(gap.asset_id)?.scrollIntoView?.({ block: 'nearest' })
      const symbol = chosen(gap)
      if (!symbol) {
        failedAny = true
        setResults((prev) => ({ ...prev, [gap.asset_id]: { error: 'no_symbol' } }))
        continue
      }
      try {
        const result = await priceHistory.fill(gap.asset_id, symbol)
        const done = result.status === 'filled' || result.status === 'no_gap'
        filledAny ||= result.filled > 0
        // A row filled as far as the trades allow changes what the gaps list
        // shows too, and its answer keeps the dialog open to be read.
        settledAny ||= done || result.status === 'trades_disagree'
        failedAny ||= !done
        setResults((prev) => ({ ...prev, [gap.asset_id]: { ...result, symbol } }))
        if (gap.symbol) {
          const day = result.status === 'trades_disagree' ? result.checked_from : null
          queryClient.setQueryData<CheckedFrom>(DISAGREE_KEY, (prev = {}) => {
            const next = { ...prev }
            if (day) next[gap.asset_id] = { day, symbol }
            else delete next[gap.asset_id]
            return next
          })
        }
      } catch (error) {
        failedAny = true
        // The market source asked to wait: this row stays to be filled later.
        const rateLimited = isAxiosError(error) && error.response?.status === 429
        setResults((prev) => ({ ...prev, [gap.asset_id]: { error: rateLimited ? 'rate_limited' : 'request' } }))
        if (rateLimited) break
      }
    }
    setRunning(false)
    setFilling(null)
    // A row with nothing left to fill still changes what the gaps list shows.
    if (settledAny) refreshValueViews(queryClient)
    if (filledAny) toast.success(t('assets.priceHistoryFilledToast'))
    if (!failedAny) onOpenChange(false)
  }

  return (
    // A fill in progress keeps the dialog open: its results belong to it.
    <Dialog open={open} onOpenChange={(next) => (running && !next ? undefined : onOpenChange(next))}>
      <DialogContent className="sm:max-w-lg" showCloseButton={!running}>
        <DialogHeader>
          <DialogTitle>{t('assets.priceHistoryDialogTitle')}</DialogTitle>
          <DialogDescription>{t('assets.priceHistoryDialogDescription')}</DialogDescription>
        </DialogHeader>
        <div className="max-h-[60vh] space-y-4 overflow-y-auto">
          {gaps.map((gap) => {
            const result = resultFor(gap)
            return (
              <div
                key={gap.asset_id}
                ref={(el) => {
                  if (el) rowRefs.current.set(gap.asset_id, el)
                  else rowRefs.current.delete(gap.asset_id)
                }}
                data-testid="price-history-row"
                aria-busy={filling === gap.asset_id}
                className="space-y-2"
              >
                <div>
                  <p className="text-sm font-medium">{gap.name}</p>
                  <p className="text-xs text-muted-foreground">
                    {t('assets.priceHistoryRange', { from: formatDay(gap.start, dateLocale), to: formatDay(gap.end, dateLocale) })}
                  </p>
                </div>
                {gap.symbol ? (
                  <p className="text-xs">{t('assets.priceHistorySymbol', { symbol: gap.symbol })}</p>
                ) : (
                  <SymbolPicker
                    gap={gap}
                    disabled={running || isDone(result)}
                    canSearch={searched.has(gap.asset_id) || searchingNow.has(gap.asset_id)}
                    onSettled={reportSettled(gap.asset_id)}
                    onChange={pickSymbol(gap.asset_id)}
                  />
                )}
                {result && (
                  <p
                    role="status"
                    className={`text-xs ${
                      !('error' in result) && result.status === 'trades_disagree'
                        ? 'text-amber-600 dark:text-amber-400'
                        : isDone(result)
                          ? 'text-emerald-600'
                          : 'text-rose-600'
                    }`}
                  >
                    {'error' in result
                      ? t(
                          result.error === 'no_symbol'
                            ? 'assets.priceHistoryResultNoSymbol'
                            : result.error === 'rate_limited'
                              ? 'assets.priceHistoryResultRateLimited'
                              : 'assets.priceHistoryResultError',
                        )
                      : statusText(t, result, dateLocale)}
                  </p>
                )}
              </div>
            )
          })}
        </div>
        <DialogFooter className="sm:items-center">
          <p aria-live="polite" className="text-xs text-muted-foreground sm:mr-auto">
            {running && filling
              ? t('assets.priceHistoryFillProgress', { current: batch.indexOf(filling) + 1, total: batch.length })
              : waiting.length > 0
                ? t('assets.priceHistorySearchProgress', {
                    done: toSearch.length - waiting.length,
                    total: toSearch.length,
                  })
                : null}
          </p>
          <Button variant="outline" disabled={running} onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
          {/* Every row has its answer before filling, so none is filled without its match. */}
          <Button disabled={running || pending.length === 0 || searchesRunning} onClick={fillAll}>
            {t('assets.priceHistoryFill')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/**
 * Search the market source for a holding's symbol. The selection is derived,
 * never copied: the user's pick while the current results contain it, else
 * their closest match, and nothing while results for the typed text are not in.
 */
function SymbolPicker({ gap, disabled, canSearch, onSettled, onChange }: {
  gap: HoldingGap
  // A fill in progress uses the symbols shown when it started.
  disabled: boolean
  // Whether this row's first search may run yet: the dialog runs them in turn.
  // What the person types is searched right away.
  canSearch: boolean
  // Whether the search for what the box says now has answered.
  onSettled: (settled: boolean) => void
  onChange: (symbol: string) => void
}) {
  const { t } = useTranslation()
  const [query, setQuery] = useState(gap.query)
  const [debounced, setDebounced] = useState(gap.query)
  const [picked, setPicked] = useState<string | null>(null)
  useEffect(() => {
    const id = setTimeout(() => setDebounced(query.trim()), 300)
    return () => clearTimeout(id)
  }, [query])
  const search = useQuery({
    queryKey: ['price-history', 'search', debounced, gap.currency],
    queryFn: () => assets.marketSearch(debounced, 6, gap.currency),
    enabled: debounced.length > 0 && (canSearch || debounced !== gap.query),
  })
  // An empty box has nothing to search, so it does not hold up the others. A
  // search typed in has no answer until it is fetched; refetching the same one
  // (the window back in focus) keeps the answer it had.
  const settled = query.trim() === debounced && (debounced.length === 0 || search.isSuccess || search.isError)
  useEffect(() => {
    onSettled(settled)
  }, [settled, onSettled])
  // Results kept from before a failed search are not shown, so not offered;
  // a search still waiting for its turn has none yet.
  const current = query.trim() === debounced && (debounced.length === 0 || search.isSuccess) && !search.isError
  const matches = useMemo(() => (current ? search.data ?? [] : []), [current, search.data])
  const selected = matches.some((m) => m.symbol === picked) ? picked! : matches[0]?.symbol ?? ''
  useEffect(() => {
    onChange(selected)
  }, [selected, onChange])

  return (
    <div className="space-y-1.5">
      <Input
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        disabled={disabled}
        aria-label={t('assets.priceHistorySearch', { name: gap.name })}
        className="h-8 text-sm"
      />
      {search.isError && !search.isFetching ? (
        <div className="flex items-center gap-2 text-xs text-rose-600">
          <span>{t('assets.priceHistorySearchFailed')}</span>
          <Button size="sm" variant="outline" className="h-6 text-xs" onClick={() => search.refetch()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : !current ? (
        <p className="text-xs text-muted-foreground">{t('common.loading')}</p>
      ) : matches.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t('assets.priceHistoryNoMatches')}</p>
      ) : (
        <div role="radiogroup" aria-label={t('assets.priceHistorySearch', { name: gap.name })} className="space-y-1">
          {matches.map((match) => (
            <label
              key={match.symbol}
              className={`flex cursor-pointer items-center gap-2 rounded-md border px-2 py-1 text-xs hover:bg-muted/50 ${selected === match.symbol ? 'border-primary' : 'border-border'}`}
            >
              <input
                type="radio"
                name={`symbol-${gap.asset_id}`}
                checked={selected === match.symbol}
                disabled={disabled}
                onChange={() => setPicked(match.symbol)}
              />
              <span className="font-medium">{match.symbol}</span>
              <span className="min-w-0 flex-1 truncate text-muted-foreground">{match.name}</span>
              {match.exchange && <span className="text-muted-foreground">{match.exchange}</span>}
            </label>
          ))}
        </div>
      )}
    </div>
  )
}
