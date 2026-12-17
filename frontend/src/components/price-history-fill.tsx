// Filling in a holding's values for the days before it was added (ADR 0080,
// ADR 0094).
//
// One dialog serves every entry point: on a holding it lists that holding,
// on the Performance tab every holding whose gap the period reaches. A row
// needs a market symbol, or for fixed income the rate it grows at. A
// market-priced holding has its own symbol; any other (a synced one) gets a
// search on what its provider calls it, with the closest match picked and
// the user free to pick another. Fixed income gets the rate its connection
// states, for the user to confirm or correct.
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { isAxiosError } from 'axios'
import { History } from 'lucide-react'
import { assets, priceHistory } from '@/lib/api'
import { formatAmountInput, formatCurrency } from '@/lib/format'
import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import type {
  AccrualIndex,
  AccrualModelInput,
  HoldingGap,
  PriceHistoryFillResult,
  PriceHistoryFillStatus,
} from '@/types'

const GAPS_KEY = ['price-history', 'gaps'] as const

// Symbol searches a dialog runs at once. The instance allows a few market
// calls a second for everyone (market_data_guard), so a dialog with many
// synced holdings searches them in turn instead of all when it opens.
const SEARCHES_AT_ONCE = 2

function usePriceHistoryGaps() {
  return useQuery({ queryKey: GAPS_KEY, queryFn: () => priceHistory.gaps() }).data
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
export function HoldingPriceHistory({ assetId, canWrite, locale, dateLocale }: {
  assetId: string
  canWrite: boolean
  /** For amounts and the rates typed in. */
  locale: string
  dateLocale: string
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const data = usePriceHistoryGaps()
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
  if (!gap && !hasFilled) return null
  // Fixed income is filled from its rate, everything else from market history.
  const fromRate = gap ? gap.kind === 'accrual' : data.accrual_asset_ids.includes(assetId)

  return (
    <div data-testid="holding-price-history" className="flex flex-wrap items-center gap-2 rounded-lg border border-border px-3 py-2">
      <History size={14} className="shrink-0 text-muted-foreground" aria-hidden />
      <p className="min-w-0 flex-1 basis-48 text-xs text-muted-foreground">
        {gap
          ? t(fromRate ? 'assets.accrualGap' : 'assets.priceHistoryGap', { date: formatDay(gap.end, dateLocale, 1) })
          : t(fromRate ? 'assets.accrualFilled' : 'assets.priceHistoryFilled')}
      </p>
      {canWrite && gap && (
        <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => setOpen(true)}>
          {t(fromRate ? 'assets.accrualFill' : 'assets.priceHistoryFill')}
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
        description={t(fromRate ? 'assets.accrualRemoveConfirm' : 'assets.priceHistoryRemoveConfirm')}
        isPending={remove.isPending}
        onClose={() => setConfirmRemove(false)}
        onConfirm={() => remove.mutate()}
      />
      {gap && (
        <PriceHistoryFillDialog gaps={[gap]} open={open} onOpenChange={setOpen} locale={locale} dateLocale={dateLocale} />
      )}
    </div>
  )
}

/** On the Performance tab: the holdings whose gap the period reaches into. */
export function PerformancePriceHistoryNotice({ periodStart, assetIds, canWrite, locale, dateLocale }: {
  periodStart: string
  /** The holdings the Performance chart is drawn from. */
  assetIds: string[]
  canWrite: boolean
  locale: string
  dateLocale: string
}) {
  const { t } = useTranslation()
  const data = usePriceHistoryGaps()
  const [open, setOpen] = useState(false)
  // A holding already filled keeps any later gap on its own page: the one
  // left after a fill is often where the market's history begins.
  const gaps = useMemo(() => {
    const inView = new Set(assetIds)
    return (data?.gaps ?? []).filter(
      (g) => inView.has(g.asset_id) && g.end >= periodStart && !g.has_filled_values,
    )
  }, [data, periodStart, assetIds])
  if (gaps.length === 0) return null
  return (
    <div data-testid="performance-price-history" className="flex flex-wrap items-center gap-3 border-t border-border px-4 py-3 sm:px-6">
      <p className="min-w-0 flex-1 basis-64 text-xs leading-relaxed text-muted-foreground">
        {t('assets.priceHistoryPerformanceHint', { count: gaps.length })}
      </p>
      {canWrite && (
        <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
          {t('assets.priceHistoryFillAll')}
        </Button>
      )}
      <PriceHistoryFillDialog gaps={gaps} open={open} onOpenChange={setOpen} locale={locale} dateLocale={dateLocale} />
    </div>
  )
}

type Translate = (key: string, options?: Record<string, unknown>) => string

function statusText(t: Translate, status: PriceHistoryFillStatus, filled: number) {
  switch (status) {
    case 'filled':
      return t('assets.priceHistoryResultFilled', { count: filled })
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

/** A unit's value: a unit can be worth a fraction of a cent (R$ 0.0102), so up to six places. */
function formatUnitValue(value: number, currency: string, locale: string) {
  try {
    return new Intl.NumberFormat(locale, {
      style: 'currency',
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 6,
    }).format(value)
  } catch {
    return formatCurrency(value, currency, locale)
  }
}

/** What a fill from a rate answered, in words. */
function accrualStatusText(t: Translate, result: PriceHistoryFillResult, gap: HoldingGap, locale: string, dateLocale: string) {
  switch (result.status) {
    case 'mismatch': {
      if (!result.on || result.expected == null || result.reported == null) return t('assets.accrualResultMismatchShort')
      const date = formatDay(result.on, dateLocale)
      // A trade or a price filled in earlier is one unit's value; the first value, the holding's before tax.
      if (result.basis === 'trade' || result.basis === 'filled') {
        return t(result.basis === 'trade' ? 'assets.accrualResultMismatchTrade' : 'assets.accrualResultMismatchFilled', {
          date,
          expected: formatUnitValue(result.expected, gap.currency, locale),
          reported: formatUnitValue(result.reported, gap.currency, locale),
        })
      }
      return t('assets.accrualResultMismatch', {
        date,
        expected: formatCurrency(result.expected, gap.currency, locale),
        reported: formatCurrency(result.reported, gap.currency, locale),
      })
    }
    case 'indexes_disabled':
      return t('assets.accrualResultIndexesDisabled')
    case 'no_data':
      return t('assets.accrualResultNoData')
    default:
      return statusText(t, result.status, result.filled)
  }
}

type RowError = 'request' | 'no_symbol' | 'no_model' | 'bad_model' | 'rate_limited'
type RowResult = PriceHistoryFillResult | { error: RowError }

/** Why a row was not filled, when the server never answered for it. */
function errorText(t: Translate, error: RowError, fromRate: boolean) {
  switch (error) {
    case 'no_symbol':
      return t('assets.priceHistoryResultNoSymbol')
    case 'no_model':
      return t('assets.accrualResultNoModel')
    case 'bad_model':
      return t('assets.accrualResultBadRate')
    case 'rate_limited':
      return t('assets.priceHistoryResultRateLimited')
    default:
      // A rate's fill asks the index source, not the market one.
      return t(fromRate ? 'assets.accrualResultError' : 'assets.priceHistoryResultError')
  }
}

const INDEXES: AccrualIndex[] = ['CDI', 'SELIC', 'IPCA']

/** A rate as typed: `index` is `fixed` for a fixed rate. Numbers stay text until sent. */
type ModelDraft = { index: 'fixed' | AccrualIndex; percent: string; rate: string }

function draftFor(gap: HoldingGap, locale: string): ModelDraft {
  const model = gap.model
  if (!model) return { index: 'fixed', percent: formatAmountInput(100, locale), rate: '' }
  return {
    index: model.kind === 'fixed' || !model.index ? 'fixed' : model.index,
    percent: formatAmountInput(model.index_percent, locale, 6),
    rate: formatAmountInput(model.annual_rate, locale, 6),
  }
}

function sameDraft(a: ModelDraft, b: ModelDraft) {
  if (a.index !== b.index || a.rate.trim() !== b.rate.trim()) return false
  return a.index === 'fixed' || a.percent.trim() === b.percent.trim()
}

// The bounds the server holds a rate to (percent).
const MIN_RATE = -99
const MAX_RATE = 1000

/** A number as the server reads it: decimal text, at most six places. */
function decimalText(value: number) {
  return String(Number(value.toFixed(6)))
}

/**
 * A rate as typed, or null when it is no number. A rate has no thousands, so
 * its one separator, a comma or a point, is the decimal one whatever the
 * number format: "100.5" is 100.5 in pt-BR too, not 1005.
 */
function parseRate(text: string): number | null {
  const cleaned = text.trim().replace(/[\s%]/g, '').replace('−', '-').replace(',', '.')
  if (!/^-?(\d+\.?\d*|\.\d+)$/.test(cleaned)) return null
  const value = Number(cleaned)
  return Number.isFinite(value) ? value : null
}

/**
 * The model to send, `missing` while a number it needs is not typed in, or
 * `invalid` when one is no number or out of bounds. An empty rate on top of
 * an index is none.
 */
function modelFrom(draft: ModelDraft): AccrualModelInput | 'missing' | 'invalid' {
  const indexed = draft.index !== 'fixed'
  if (!draft.rate.trim() && !indexed) return 'missing'
  const rate = draft.rate.trim() ? parseRate(draft.rate) : 0
  if (rate == null || rate < MIN_RATE || rate > MAX_RATE) return 'invalid'
  if (draft.index === 'fixed') return { kind: 'fixed', annual_rate: decimalText(rate), index: null, index_percent: '100' }
  if (!draft.percent.trim()) return 'missing'
  const percent = parseRate(draft.percent)
  if (percent == null || percent <= 0 || percent > MAX_RATE) return 'invalid'
  return { kind: 'indexed', annual_rate: decimalText(rate), index: draft.index, index_percent: decimalText(percent) }
}

function PriceHistoryFillDialog({ gaps: currentGaps, open, onOpenChange, locale, dateLocale }: {
  gaps: HoldingGap[]
  open: boolean
  onOpenChange: (open: boolean) => void
  locale: string
  dateLocale: string
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [symbols, setSymbols] = useState<Record<string, string>>({})
  // The rate each fixed-income row grows at, as typed.
  const [drafts, setDrafts] = useState<Record<string, ModelDraft>>({})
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
      setDrafts(
        Object.fromEntries(currentGaps.filter((g) => g.kind === 'accrual').map((g) => [g.asset_id, draftFor(g, locale)])),
      )
    } else {
      setResults({})
      setSymbols({})
      setDrafts({})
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
  const fromRate = (gap: HoldingGap) => gap.kind === 'accrual'
  const toSearch = gaps.filter((g) => !fromRate(g) && !g.symbol)
  const waiting = toSearch.filter((g) => !searched.has(g.asset_id))
  const searchingNow = new Set(waiting.slice(0, SEARCHES_AT_ONCE).map((g) => g.asset_id))
  // Filled, or nothing left to fill (another tab got there first): done either way.
  const isDone = (result: RowResult | undefined) =>
    !!result && !('error' in result) && (result.status === 'filled' || result.status === 'no_gap')
  const pending = gaps.filter((g) => !isDone(results[g.asset_id]))
  // Fill waits for every row still to fill to have its current answer, a new
  // search typed in after the first included. A row whose search found
  // nothing does not hold up the others: it is reported on its own.
  const searchesRunning = pending.some((g) => !fromRate(g) && !g.symbol && settled[g.asset_id] !== true)
  // Every row is filled from its rate, none is, or some of each.
  const rateRows = gaps.filter(fromRate).length
  const kinds = rateRows === 0 ? 'market' : rateRows === gaps.length ? 'accrual' : 'mixed'
  const fillLabel = t(
    kinds === 'market' ? 'assets.priceHistoryFill' : kinds === 'accrual' ? 'assets.accrualFill' : 'assets.priceHistoryFillAll',
  )

  async function fillAll() {
    setRunning(true)
    setBatch(pending.map((g) => g.asset_id))
    let filledAny = false
    let settledAny = false
    let failedAny = false
    // Once the market source asks to wait, its rows stay to be filled later;
    // a rate needs no market data, so those rows still go.
    let marketWaiting = false
    for (const gap of pending) {
      if (marketWaiting && !fromRate(gap)) continue
      setFilling(gap.asset_id)
      rowRefs.current.get(gap.asset_id)?.scrollIntoView?.({ block: 'nearest' })
      const source = fromRate(gap) ? modelFrom(drafts[gap.asset_id] ?? draftFor(gap, locale)) : chosen(gap)
      if (!source || source === 'missing' || source === 'invalid') {
        failedAny = true
        const error = !fromRate(gap) ? 'no_symbol' : source === 'invalid' ? 'bad_model' : 'no_model'
        setResults((prev) => ({ ...prev, [gap.asset_id]: { error } }))
        continue
      }
      try {
        const result = await priceHistory.fill(gap.asset_id, source)
        const done = result.status === 'filled' || result.status === 'no_gap'
        filledAny ||= result.status === 'filled'
        settledAny ||= done
        failedAny ||= !done
        setResults((prev) => ({ ...prev, [gap.asset_id]: result }))
      } catch (error) {
        failedAny = true
        // The market source asked to wait: this row stays to be filled later.
        const rateLimited = isAxiosError(error) && error.response?.status === 429
        setResults((prev) => ({ ...prev, [gap.asset_id]: { error: rateLimited ? 'rate_limited' : 'request' } }))
        if (rateLimited) marketWaiting = true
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
          <DialogTitle>
            {t(kinds === 'market' ? 'assets.priceHistoryDialogTitle' : kinds === 'accrual' ? 'assets.accrualDialogTitle' : 'assets.fillDialogTitle')}
          </DialogTitle>
          <DialogDescription>
            {t(
              kinds === 'market'
                ? 'assets.priceHistoryDialogDescription'
                : kinds === 'accrual'
                  ? 'assets.accrualDialogDescription'
                  : 'assets.fillDialogDescription',
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="max-h-[60vh] space-y-4 overflow-y-auto">
          {gaps.map((gap) => {
            const result = results[gap.asset_id]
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
                {fromRate(gap) ? (
                  <RatePicker
                    gap={gap}
                    draft={drafts[gap.asset_id] ?? draftFor(gap, locale)}
                    stated={gap.model ? draftFor(gap, locale) : null}
                    disabled={running || isDone(result)}
                    onChange={(draft) => setDrafts((prev) => ({ ...prev, [gap.asset_id]: draft }))}
                  />
                ) : gap.symbol ? (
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
                    className={`text-xs ${isDone(result) ? 'text-emerald-600' : 'text-rose-600'}`}
                  >
                    {'error' in result
                      ? errorText(t, result.error, fromRate(gap))
                      : fromRate(gap)
                        ? accrualStatusText(t, result, gap, locale, dateLocale)
                        : statusText(t, result.status, result.filled)}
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
            {fillLabel}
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
  // An empty box has nothing to search, so it does not hold up the others.
  const settled =
    query.trim() === debounced &&
    !search.isFetching &&
    (debounced.length === 0 || search.isSuccess || search.isError)
  useEffect(() => {
    onSettled(settled)
  }, [settled, onSettled])
  // Results kept from before a failed search are not shown, so not offered;
  // a search still waiting for its turn has none yet.
  const current =
    query.trim() === debounced &&
    (debounced.length === 0 || search.isSuccess) &&
    !search.isFetching &&
    !search.isError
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

/**
 * The rate a fixed-income row grows at: a fixed rate a year, or a percentage
 * of an index plus a rate a year on top. Starts from what the connection
 * states, when it does, and says so while it is unchanged.
 */
function RatePicker({ gap, draft, stated, disabled, onChange }: {
  gap: HoldingGap
  draft: ModelDraft
  /** What the connection states, as a draft; null when it states nothing. */
  stated: ModelDraft | null
  disabled: boolean
  onChange: (draft: ModelDraft) => void
}) {
  const { t } = useTranslation()
  const id = `rate-${gap.asset_id}`
  const indexed = draft.index !== 'fixed'
  return (
    // One group per holding: on the Performance tab the rows repeat the same labels.
    <fieldset className="min-w-0 space-y-1.5">
      <legend className="sr-only">{gap.name}</legend>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
        <div className="space-y-1">
          <Label htmlFor={`${id}-index`} className="text-xs">{t('assets.accrualGrowsAt')}</Label>
          <Select
            value={draft.index}
            disabled={disabled}
            onValueChange={(value) => {
              const next = value as ModelDraft['index']
              // A fixed rate and a rate on top of an index are different
              // numbers: moving between the two starts the rate over.
              const sameKind = (next === 'fixed') === (draft.index === 'fixed')
              onChange({ ...draft, index: next, rate: sameKind ? draft.rate : '' })
            }}
          >
            <SelectTrigger id={`${id}-index`} className="h-8 w-full text-sm">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="fixed">{t('assets.accrualFixed')}</SelectItem>
              {INDEXES.map((index) => (
                <SelectItem key={index} value={index}>{index}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        {indexed && (
          <div className="space-y-1">
            <Label htmlFor={`${id}-percent`} className="text-xs">{t('assets.accrualPercent', { index: draft.index })}</Label>
            <Input
              id={`${id}-percent`}
              inputMode="decimal"
              value={draft.percent}
              disabled={disabled}
              onChange={(e) => onChange({ ...draft, percent: e.target.value })}
              className="h-8 text-sm"
            />
          </div>
        )}
        <div className="space-y-1">
          <Label htmlFor={`${id}-rate`} className="text-xs">
            {t(indexed ? 'assets.accrualPlus' : 'assets.accrualRate')}
          </Label>
          <Input
            id={`${id}-rate`}
            inputMode="decimal"
            value={draft.rate}
            disabled={disabled}
            placeholder={indexed ? '0' : undefined}
            onChange={(e) => onChange({ ...draft, rate: e.target.value })}
            className="h-8 text-sm"
          />
        </div>
      </div>
      {stated && sameDraft(draft, stated) && (
        <p className="text-xs text-muted-foreground">{t('assets.accrualFromConnection')}</p>
      )}
    </fieldset>
  )
}
