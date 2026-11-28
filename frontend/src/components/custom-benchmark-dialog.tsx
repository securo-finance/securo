import { useEffect, useId, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Plus, Scale, Search, Trash2, X } from 'lucide-react'
import { toast } from 'sonner'

import { assets } from '@/lib/api'
import {
  MAX_CUSTOM_BENCHMARK_COMPONENTS,
  MIN_CUSTOM_BENCHMARK_COMPONENTS,
  equalSplitWeights,
  sumWeightBps,
} from '@/lib/portfolio-performance-utils'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import type {
  BenchmarkMatch,
  CustomBenchmark,
  CustomBenchmarkComponent,
  CustomBenchmarkInput,
} from '@/types'

interface ComponentRow extends Omit<CustomBenchmarkComponent, 'weight'> {
  weightInput: string
}

function apiErrorDetail(error: unknown): string | null {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === 'string' && detail.trim() ? detail : null
}

function componentKey(component: Pick<CustomBenchmarkComponent, 'provider' | 'symbol'>): string {
  return `${component.provider}:${component.symbol.toUpperCase()}`
}

function isValidWeightInput(raw: string): boolean {
  const trimmed = raw.trim()
  if (!/^\d+(?:\.\d{1,2})?$/.test(trimmed)) return false
  const value = Number(trimmed)
  return Number.isFinite(value) && value >= 0.01 && value <= 99.99
}

function parseWeightForSum(raw: string): number {
  const trimmed = raw.trim()
  if (!trimmed) return 0
  const value = Number(trimmed)
  return Number.isFinite(value) && value > 0 ? value : 0
}

function initialRows(editing: CustomBenchmark | null): ComponentRow[] {
  if (!editing) return []
  return editing.components.map((component) => ({
    provider: component.provider,
    symbol: component.symbol,
    name: component.name,
    exchange: component.exchange,
    weightInput: String(Number(Number(component.weight).toFixed(2))),
  }))
}

export function CustomBenchmarkDialog({
  open,
  onOpenChange,
  workspaceId,
  editing,
  onSaved,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspaceId: string
  editing: CustomBenchmark | null
  onSaved: (benchmark: CustomBenchmark, isNew: boolean) => void
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl">
        {open && (
          <CustomBenchmarkForm
            key={editing?.id ?? 'new'}
            workspaceId={workspaceId}
            editing={editing}
            onClose={() => onOpenChange(false)}
            onSaved={onSaved}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function CustomBenchmarkForm({
  workspaceId,
  editing,
  onClose,
  onSaved,
}: {
  workspaceId: string
  editing: CustomBenchmark | null
  onClose: () => void
  onSaved: (benchmark: CustomBenchmark, isNew: boolean) => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const nameInputId = useId()
  const searchInputId = useId()

  const [name, setName] = useState(() => editing?.name ?? '')
  const [rows, setRows] = useState<ComponentRow[]>(() => initialRows(editing))
  const [searchQuery, setSearchQuery] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(searchQuery.trim()), 400)
    return () => window.clearTimeout(timer)
  }, [searchQuery])

  const existingKeys = useMemo(() => new Set(rows.map(componentKey)), [rows])
  const canAddMore = rows.length < MAX_CUSTOM_BENCHMARK_COMPONENTS
  const searchEnabled = debouncedQuery.length >= 2 && canAddMore

  const search = useQuery({
    queryKey: ['benchmark-search', debouncedQuery],
    queryFn: () => assets.benchmarkSearch(debouncedQuery),
    enabled: searchEnabled,
    staleTime: 15 * 60 * 1000,
    gcTime: 60 * 60 * 1000,
    retry: 1,
  })

  const searchMatches = useMemo(
    () =>
      (search.data ?? []).filter(
        (match): match is BenchmarkMatch & { provider: 'yahoo' | 'b3' } =>
          (match.provider === 'yahoo' || match.provider === 'b3') &&
          !existingKeys.has(componentKey({ provider: match.provider, symbol: match.symbol })),
      ),
    [search.data, existingKeys],
  )

  const totalBps = useMemo(
    () => sumWeightBps(rows.map((row) => parseWeightForSum(row.weightInput))),
    [rows],
  )
  const hasInvalidNonEmptyWeight = useMemo(
    () => rows.some((row) => row.weightInput.trim() !== '' && !isValidWeightInput(row.weightInput)),
    [rows],
  )
  const allWeightsValid = useMemo(
    () => rows.every((row) => isValidWeightInput(row.weightInput)),
    [rows],
  )

  const canSave =
    name.trim().length > 0 &&
    rows.length >= MIN_CUSTOM_BENCHMARK_COMPONENTS &&
    rows.length <= MAX_CUSTOM_BENCHMARK_COMPONENTS &&
    allWeightsValid &&
    totalBps === 10_000

  const saveMutation = useMutation({
    mutationFn: (payload: CustomBenchmarkInput) =>
      editing
        ? assets.updateCustomBenchmark(editing.id, payload, workspaceId)
        : assets.createCustomBenchmark(payload, workspaceId),
    onSuccess: (saved) => {
      const isNew = !editing
      queryClient.setQueryData<CustomBenchmark[]>(['custom-benchmarks', workspaceId], (prev = []) =>
        isNew ? [...prev, saved] : prev.map((item) => (item.id === saved.id ? saved : item)),
      )
      void queryClient.invalidateQueries({ queryKey: ['custom-benchmarks', workspaceId] })
      if (!isNew) {
        void queryClient.invalidateQueries({ queryKey: ['asset-performance', workspaceId] })
      }
      toast.success(
        t(isNew ? 'assets.customBenchmarkCreated' : 'assets.customBenchmarkUpdated', {
          name: saved.name,
        }),
      )
      onSaved(saved, isNew)
      onClose()
    },
    onError: (error) => {
      toast.error(apiErrorDetail(error) ?? t('assets.customBenchmarkSaveError'))
    },
  })

  const addComponent = (match: BenchmarkMatch & { provider: 'yahoo' | 'b3' }) => {
    if (!canAddMore) return
    const normalizedSymbol = match.symbol.trim().toUpperCase()
    const key = `${match.provider}:${normalizedSymbol}`
    if (existingKeys.has(key)) return
    setRows((current) => [
      ...current,
      {
        provider: match.provider,
        symbol: normalizedSymbol,
        name: match.name,
        exchange: match.exchange,
        weightInput: '',
      },
    ])
    setSearchQuery('')
    setDebouncedQuery('')
  }

  const updateRowWeight = (key: string, weightInput: string) => {
    setRows((current) =>
      current.map((row) => (componentKey(row) === key ? { ...row, weightInput } : row)),
    )
  }

  const removeRow = (key: string) => {
    setRows((current) => current.filter((row) => componentKey(row) !== key))
  }

  const distributeEqually = () => {
    if (rows.length < MIN_CUSTOM_BENCHMARK_COMPONENTS) return
    const weights = equalSplitWeights(rows.length)
    setRows((current) =>
      current.map((row, index) => ({
        ...row,
        weightInput: String(weights[index] ?? ''),
      })),
    )
  }

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault()
    if (!canSave || saveMutation.isPending) return
    saveMutation.mutate({
      name: name.trim(),
      components: rows.map((row) => ({
        provider: row.provider,
        symbol: row.symbol,
        name: row.name,
        exchange: row.exchange,
        weight: Number(Number(row.weightInput.trim()).toFixed(2)),
      })),
    })
  }

  const totalPercent = Number((totalBps / 100).toFixed(2))
  const totalStatusTone = hasInvalidNonEmptyWeight
    ? 'text-rose-600 dark:text-rose-400'
    : totalBps === 10_000
      ? 'text-emerald-700 dark:text-emerald-400'
      : totalBps > 10_000
        ? 'text-rose-600 dark:text-rose-400'
        : 'text-amber-700 dark:text-amber-400'

  const totalStatusText =
    totalBps === 10_000
      ? t('assets.customBenchmarkTotalExact')
      : totalBps < 10_000
        ? t('assets.customBenchmarkTotalRemaining', {
            total: totalPercent,
            remaining: Number(((10_000 - totalBps) / 100).toFixed(2)),
          })
        : t('assets.customBenchmarkTotalOver', {
            total: totalPercent,
            over: Number(((totalBps - 10_000) / 100).toFixed(2)),
          })

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <DialogHeader>
        <DialogTitle>
          {editing
            ? t('assets.customBenchmarkEditTitle')
            : t('assets.customBenchmarkCreateTitle')}
        </DialogTitle>
        <DialogDescription>{t('assets.customBenchmarkDialogDescription')}</DialogDescription>
      </DialogHeader>

      <div className="space-y-1.5">
        <Label htmlFor={nameInputId}>{t('assets.customBenchmarkNameLabel')}</Label>
        <Input
          id={nameInputId}
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder={t('assets.customBenchmarkNamePlaceholder')}
          maxLength={80}
          required
        />
      </div>

      {canAddMore && (
        <div className="space-y-1.5">
          <Label htmlFor={searchInputId}>{t('assets.customBenchmarkSearchLabel')}</Label>
          <div className="relative">
            <Search
              size={16}
              className="absolute start-3 top-1/2 -translate-y-1/2 text-muted-foreground"
              aria-hidden="true"
            />
            <Input
              id={searchInputId}
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
              placeholder={t('assets.customBenchmarkSearchPlaceholder')}
              className="ps-9 pe-10"
            />
            {searchQuery && (
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => setSearchQuery('')}
                className="absolute end-1 top-1/2 -translate-y-1/2"
                aria-label={t('common.close')}
              >
                <X size={15} aria-hidden="true" />
              </Button>
            )}
          </div>

          {searchQuery.trim().length >= 2 && (
            <div
              className="rounded-md border border-border bg-card"
              aria-live="polite"
              aria-busy={search.isFetching || searchQuery.trim() !== debouncedQuery}
            >
              {search.isFetching || searchQuery.trim() !== debouncedQuery ? (
                <div className="space-y-2 p-2">
                  <Skeleton className="h-9" />
                  <Skeleton className="h-9" />
                </div>
              ) : search.isError ? (
                <p className="p-3 text-xs text-rose-600 dark:text-rose-400">
                  {apiErrorDetail(search.error) ?? t('assets.performanceLoadError')}
                </p>
              ) : searchMatches.length > 0 ? (
                <div className="max-h-44 overflow-y-auto p-1">
                  {searchMatches.map((match) => (
                    <button
                      key={componentKey(match)}
                      type="button"
                      onClick={() => addComponent(match)}
                      className="flex min-h-10 w-full items-center gap-3 rounded-md px-3 py-2 text-start outline-none hover:bg-muted/60 focus-visible:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium">{match.name}</span>
                        <span className="block text-xs text-muted-foreground">
                          {match.symbol}
                          {match.exchange ? ` · ${match.exchange}` : ''}
                        </span>
                      </span>
                      <Plus
                        size={15}
                        className="shrink-0 text-muted-foreground"
                        aria-hidden="true"
                      />
                    </button>
                  ))}
                </div>
              ) : (
                <p className="p-3 text-xs text-muted-foreground">
                  {t('assets.benchmarkNoResults')}
                </p>
              )}
            </div>
          )}
        </div>
      )}

      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm font-medium">
            {t('assets.customBenchmarkComponentsLabel', {
              count: rows.length,
              max: MAX_CUSTOM_BENCHMARK_COMPONENTS,
            })}
          </span>
          {rows.length >= MIN_CUSTOM_BENCHMARK_COMPONENTS && (
            <Button type="button" variant="outline" size="sm" onClick={distributeEqually}>
              <Scale size={14} aria-hidden="true" />
              {t('assets.customBenchmarkSplitEqually')}
            </Button>
          )}
        </div>

        {rows.length === 0 ? (
          <p className="rounded-lg border border-dashed border-border p-4 text-center text-xs text-muted-foreground">
            {t('assets.customBenchmarkNoComponents')}
          </p>
        ) : (
          <div className="space-y-2">
            {rows.map((row) => {
              const key = componentKey(row)
              const rowInvalid =
                row.weightInput.trim() !== '' && !isValidWeightInput(row.weightInput)
              return (
                <div
                  key={key}
                  className="flex items-center gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2"
                >
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium">{row.name}</p>
                    <p className="truncate text-xs text-muted-foreground">
                      {row.symbol}
                      {row.exchange ? ` · ${row.exchange}` : ''}
                    </p>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Input
                      type="number"
                      min="0.01"
                      max="99.99"
                      step="any"
                      value={row.weightInput}
                      onChange={(event) => updateRowWeight(key, event.target.value)}
                      aria-label={t('assets.customBenchmarkWeightLabel', { name: row.name })}
                      aria-invalid={rowInvalid}
                      placeholder="0"
                      className="h-8 w-24 text-end tabular-nums"
                    />
                    <span className="text-xs font-medium text-muted-foreground">%</span>
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    onClick={() => removeRow(key)}
                    aria-label={t('assets.customBenchmarkRemoveComponent', {
                      name: row.name,
                    })}
                    className="text-muted-foreground hover:text-destructive"
                  >
                    <Trash2 size={14} aria-hidden="true" />
                  </Button>
                </div>
              )
            })}
          </div>
        )}

        {rows.length > 0 && (
          <div className="space-y-1 pt-1" aria-live="polite">
            <p className={`text-xs font-medium tabular-nums ${totalStatusTone}`}>
              {totalStatusText}
            </p>
            {rows.length < MIN_CUSTOM_BENCHMARK_COMPONENTS && (
              <p className="text-xs text-muted-foreground">
                {t('assets.customBenchmarkNeedMoreComponents', {
                  min: MIN_CUSTOM_BENCHMARK_COMPONENTS,
                })}
              </p>
            )}
            {hasInvalidNonEmptyWeight && (
              <p className="text-xs text-rose-600 dark:text-rose-400">
                {t('assets.customBenchmarkInvalidWeight')}
              </p>
            )}
          </div>
        )}
      </div>

      <DialogFooter>
        <Button
          type="button"
          variant="outline"
          onClick={onClose}
          disabled={saveMutation.isPending}
        >
          {t('common.cancel')}
        </Button>
        <Button type="submit" disabled={!canSave || saveMutation.isPending}>
          {saveMutation.isPending && (
            <Loader2 size={14} className="animate-spin" aria-hidden="true" />
          )}
          {saveMutation.isPending ? t('common.saving') : t('common.save')}
        </Button>
      </DialogFooter>
    </form>
  )
}
