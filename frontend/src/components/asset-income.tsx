import { useId, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { CheckIcon, ChevronDownIcon, Coins, Link2, Pencil, Plus, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { Hint } from '@/components/ui/tooltip'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { assets as assetsApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { formatAmountInput, formatCurrency, parseAmountInput } from '@/lib/format'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { localDateString } from '@/lib/date-utils'
import { cn, normalizeText } from '@/lib/utils'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import type { Asset, AssetIncome, AssetIncomeType, Transaction, TransactionAssetLink } from '@/types'

const ASSET_INCOME_TYPES: AssetIncomeType[] = ['dividend', 'interest_on_equity', 'interest', 'other']

const CENT = 0.005

function toMoney(value: number): string {
  return value.toFixed(2)
}

/** An amount typed in the user's format, or 0 when the field is empty. */
function parseOrZero(value: string, locale: string): number | null {
  if (!value.trim()) return 0
  return parseAmountInput(value, locale)
}

function holdingLabel(asset: Asset): string {
  return asset.ticker && asset.ticker !== asset.name ? `${asset.ticker} · ${asset.name}` : asset.name
}

/** A holding, searched by ticker or name: a workspace can hold hundreds. */
function HoldingPicker({
  id,
  value,
  holding,
  options,
  onChange,
}: {
  id: string
  value: string
  /** The chosen holding, also when it is no longer among the options. */
  holding: Asset | undefined
  options: Asset[]
  onChange: (assetId: string) => void
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const changeOpen = (next: boolean) => {
    setOpen(next)
    if (!next) setSearch('')
  }
  return (
    <Popover open={open} onOpenChange={changeOpen}>
      <PopoverTrigger asChild>
        <button
          id={id}
          type="button"
          role="combobox"
          aria-expanded={open}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault()
              changeOpen(true)
            }
          }}
          className="flex h-9 w-full items-center justify-between gap-2 rounded-md border border-muted-foreground bg-card px-3 py-2 text-start text-sm shadow-xs transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:bg-input/30 dark:hover:bg-input/50"
        >
          <span className={cn('min-w-0 flex-1 truncate', !holding && 'text-muted-foreground')}>
            {holding ? holdingLabel(holding) : t('assetIncome.chooseHolding')}
          </span>
          <ChevronDownIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        collisionPadding={8}
        className="w-[var(--radix-popover-trigger-width)] min-w-[min(18rem,calc(100vw-2rem))] max-w-[calc(100vw-2rem)] max-h-[var(--radix-popover-content-available-height)] overflow-hidden p-0"
      >
        <Command
          filter={(itemValue, query, keywords) =>
            normalizeText((keywords ?? [itemValue]).join(' ')).includes(normalizeText(query).trim()) ? 1 : 0
          }
        >
          <CommandInput
            aria-label={t('assetIncome.searchHolding')}
            placeholder={t('assetIncome.searchHolding')}
            value={search}
            onValueChange={setSearch}
          />
          <CommandList
            aria-label={t('assetIncome.holding')}
            className="min-h-0 max-h-[calc(var(--radix-popover-content-available-height)_-_2.5rem)]"
            // Filtering keeps the panel's height, so the search field does
            // not jump while someone types.
            style={{ height: Math.max(72, Math.min(300, options.length * 36)) }}
          >
            <CommandEmpty>{t('common.noResults')}</CommandEmpty>
            <CommandGroup>
              {options.map((a) => (
                <CommandItem
                  key={a.id}
                  value={a.id}
                  keywords={[a.ticker ?? '', a.name]}
                  className={cn('cursor-pointer', value === a.id && 'bg-muted')}
                  onSelect={() => {
                    onChange(a.id)
                    changeOpen(false)
                  }}
                >
                  <span className="min-w-0 flex-1 truncate">{holdingLabel(a)}</span>
                  <span className="shrink-0 text-xs text-muted-foreground">{a.currency}</span>
                  {value === a.id && <CheckIcon className="size-4 shrink-0" aria-hidden="true" />}
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

function IncomeTypeSelect({
  id,
  value,
  onChange,
}: {
  id: string
  value: AssetIncomeType
  onChange: (value: AssetIncomeType) => void
}) {
  const { t } = useTranslation()
  return (
    <Select value={value} onValueChange={(v) => onChange(v as AssetIncomeType)}>
      <SelectTrigger id={id} className="w-full">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {ASSET_INCOME_TYPES.map((type) => (
          <SelectItem key={type} value={type} textValue={t(`assetIncome.types.${type}`)}>
            {t(`assetIncome.types.${type}`)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

/** Enter or edit a payout on a holding. A payout backed by a credit takes its
 * date and what reached the account from the credit; only the rest changes. */
export function AssetIncomeDialog({
  asset,
  income,
  open,
  onClose,
  onSaved,
}: {
  asset: Pick<Asset, 'id' | 'name' | 'ticker' | 'currency'>
  income: AssetIncome | null
  open: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const id = useId()
  const linked = income?.cash_transaction_id != null
  // A payout stays in the currency it was recorded in, even after the
  // holding's changes; only a new one takes the holding's.
  const payoutCurrency = income?.currency ?? asset.currency
  const [type, setType] = useState<AssetIncomeType>('dividend')
  const [gross, setGross] = useState('')
  const [tax, setTax] = useState('')
  const [date, setDate] = useState(localDateString)
  const [exDate, setExDate] = useState('')
  const [notes, setNotes] = useState('')

  const [source, setSource] = useState<{ open: boolean; id: string | null } | null>(null)
  if (!source || source.open !== open || source.id !== (income?.id ?? null)) {
    setSource({ open, id: income?.id ?? null })
    if (open) {
      setType(income?.income_type ?? 'dividend')
      setGross(income ? formatAmountInput(Number(income.amount), locale) : '')
      setTax(income && Number(income.tax_withheld) ? formatAmountInput(Number(income.tax_withheld), locale) : '')
      setDate(income?.date ?? localDateString())
      setExDate(income?.ex_date ?? '')
      setNotes(income?.notes ?? '')
    }
  }

  const grossValue = linked ? Number(income!.net_amount) + (parseOrZero(tax, locale) ?? 0) : parseAmountInput(gross, locale)
  const taxValue = parseOrZero(tax, locale)
  const valid = grossValue != null && grossValue > 0 && taxValue != null && taxValue >= 0 && taxValue < grossValue

  const save = useMutation({
    mutationFn: () => {
      const common = {
        income_type: type,
        tax_withheld: toMoney(taxValue!),
        ex_date: exDate || null,
        notes: notes.trim() || null,
      }
      if (income) {
        return assetsApi.updateIncome(
          income.id,
          linked ? common : { ...common, amount: toMoney(grossValue!), date },
        )
      }
      return assetsApi.createIncome(asset.id, { ...common, amount: toMoney(grossValue!), date })
    },
    onSuccess: () => {
      onSaved()
      onClose()
      toast.success(t('assetIncome.saved'))
    },
    onError: (e) => toast.error(extractApiError(e, t('common.error'))),
  })

  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto max-w-md">
        <DialogHeader>
          <DialogTitle>
            {income ? t('assetIncome.editTitle') : t('assetIncome.addTitle')} · {asset.ticker || asset.name}
          </DialogTitle>
          {linked && (
            <DialogDescription>
              {t('assetIncome.linkedNote', { description: income?.cash_description ?? '' })}
            </DialogDescription>
          )}
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor={`${id}-type`}>{t('assetIncome.type')}</Label>
            <IncomeTypeSelect id={`${id}-type`} value={type} onChange={setType} />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor={`${id}-gross`}>{t('assetIncome.gross')}</Label>
              {linked ? (
                <p id={`${id}-gross`} className="h-9 flex items-center text-sm tabular-nums">
                  {grossValue != null ? formatCurrency(grossValue, payoutCurrency, locale) : '—'}
                </p>
              ) : (
                <Input id={`${id}-gross`} inputMode="decimal" value={gross} onChange={(e) => setGross(e.target.value)} />
              )}
            </div>
            <div className="space-y-2">
              <Label htmlFor={`${id}-tax`}>{t('assetIncome.taxWithheld')}</Label>
              <Input id={`${id}-tax`} inputMode="decimal" value={tax} onChange={(e) => setTax(e.target.value)} placeholder="0" />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label id={`${id}-date-label`}>{t('assetIncome.paymentDate')}</Label>
              <DatePickerInput value={date} onChange={setDate} disabled={linked} labelledBy={`${id}-date-label`} />
            </div>
            <div className="space-y-2">
              <Label id={`${id}-ex-label`}>{t('assetIncome.exDate')}</Label>
              <DatePickerInput value={exDate} onChange={setExDate} clearable labelledBy={`${id}-ex-label`} placeholder={t('assetIncome.exDateNone')} />
            </div>
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-notes`}>{t('assetIncome.notes')}</Label>
            <Input id={`${id}-notes`} value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={2000} />
          </div>
          {valid && (
            <div className="flex items-center justify-between p-3 rounded-lg border border-border bg-muted/30">
              <span className="text-xs font-medium text-muted-foreground">{t('assetIncome.net')}</span>
              <span className="text-sm font-bold tabular-nums">
                {formatCurrency(grossValue! - taxValue!, payoutCurrency, locale)}
              </span>
            </div>
          )}
          {grossValue != null && taxValue != null && taxValue >= grossValue && grossValue > 0 && (
            <p className="text-xs text-rose-600 dark:text-rose-400">{t('assetIncome.taxTooHigh')}</p>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
          <Button onClick={() => save.mutate()} disabled={!valid || save.isPending}>{t('common.save')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** A holding's payouts, under its ledger: totals, rows, add, edit and delete. */
export function AssetIncomeSection({
  asset,
  canWrite,
  mask,
  onChanged,
}: {
  asset: Asset
  canWrite: boolean
  mask: (v: string) => string
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const queryClient = useQueryClient()
  const [editing, setEditing] = useState<AssetIncome | 'new' | null>(null)
  const { data: incomes, isLoading } = useQuery({
    queryKey: ['asset-incomes', asset.id],
    queryFn: () => assetsApi.incomes(asset.id),
  })

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['asset-incomes', asset.id] })
    invalidateFinancialQueries(queryClient)
    onChanged()
  }

  const remove = useMutation({
    mutationFn: (incomeId: string) => assetsApi.deleteIncome(incomeId),
    onSuccess: () => {
      refresh()
      toast.success(t('assetIncome.deleted'))
    },
    onError: (e) => toast.error(extractApiError(e, t('common.error'))),
  })

  const rows = incomes ?? []
  if (!isLoading && rows.length === 0 && !canWrite) return null

  return (
    <div className="border-t border-border bg-muted/10 px-4 py-4 space-y-3" data-testid="asset-income-section">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider">
            {t('assetIncome.sectionTitle')}
          </p>
          {asset.income_net != null && (
            <p className="text-xs text-muted-foreground tabular-nums">
              {t('assetIncome.received', {
                net: mask(formatCurrency(Number(asset.income_net), asset.currency, locale)),
                gross: mask(formatCurrency(Number(asset.income_gross ?? asset.income_net), asset.currency, locale)),
              })}
            </p>
          )}
        </div>
        {canWrite && (
          <Button size="sm" variant="outline" className="h-7 px-2 text-xs gap-1 shrink-0" onClick={() => setEditing('new')}>
            <Plus size={13} />
            {t('assetIncome.add')}
          </Button>
        )}
      </div>
      {isLoading ? (
        <Skeleton className="h-12 w-full rounded-lg" />
      ) : rows.length === 0 ? (
        <p className="text-xs text-muted-foreground py-1">{t('assetIncome.none')}</p>
      ) : (
        <div className="rounded-lg border border-border overflow-hidden divide-y divide-border bg-card">
          {rows.map((row) => (
            <div key={row.id} className="flex items-center gap-3 px-3 py-2">
              <span className="text-[10px] font-semibold px-1.5 py-0 rounded border border-emerald-300 text-emerald-700 dark:border-emerald-800 dark:text-emerald-400 shrink-0">
                {t(`assetIncome.types.${row.income_type}`)}
              </span>
              <span className="text-[11px] text-muted-foreground tabular-nums flex-1 min-w-0 truncate">
                {new Date(row.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                {row.ex_date && <> · {t('assetIncome.exShort', { date: new Date(row.ex_date + 'T00:00:00').toLocaleDateString(dateLocale) })}</>}
                {Number(row.tax_withheld) > 0 && (
                  <> · {t('assetIncome.taxShort', { amount: mask(formatCurrency(Number(row.tax_withheld), row.currency, locale)) })}</>
                )}
              </span>
              {row.cash_transaction_id && (
                <Hint label={t('assetIncome.linkedHint', { description: row.cash_description ?? '' })}>
                  <span className="text-muted-foreground shrink-0" role="img" aria-label={t('assetIncome.linkedHint', { description: row.cash_description ?? '' })}>
                    <Link2 size={12} />
                  </span>
                </Hint>
              )}
              <span className="text-xs font-semibold tabular-nums text-emerald-700 dark:text-emerald-400">
                {mask(formatCurrency(Number(row.net_amount), row.currency, locale))}
              </span>
              {canWrite && (
                <>
                  <Hint label={t('common.edit')}>
                    <button
                      type="button"
                      onClick={() => setEditing(row)}
                      aria-label={t('common.edit')}
                      className="p-1 rounded text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                    >
                      <Pencil size={12} />
                    </button>
                  </Hint>
                  <Hint label={t('common.delete')}>
                    <button
                      type="button"
                      onClick={() => remove.mutate(row.id)}
                      disabled={remove.isPending}
                      aria-label={t('common.delete')}
                      className="p-1 rounded text-muted-foreground hover:text-rose-600 hover:bg-muted transition-colors disabled:opacity-50 disabled:pointer-events-none"
                    >
                      <Trash2 size={12} />
                    </button>
                  </Hint>
                </>
              )}
            </div>
          ))}
        </div>
      )}
      <AssetIncomeDialog
        asset={asset}
        income={editing === 'new' ? null : editing}
        open={editing != null}
        onClose={() => setEditing(null)}
        onSaved={refresh}
      />
    </div>
  )
}

/** The chip a linked credit shows in the transactions list. */
export function AssetLinkChip({
  links,
  onClick,
}: {
  links: TransactionAssetLink[]
  onClick?: () => void
}) {
  const { t } = useTranslation()
  const label = links.length === 1
    ? t('assetIncome.chipOne', {
        type: t(`assetIncome.types.${links[0].income_type}`),
        asset: links[0].ticker || links[0].asset_name,
      })
    : t('assetIncome.chipMany', { n: links.length })
  const names = links.map((l) => l.ticker || l.asset_name).join(', ')
  const className = 'inline-flex max-w-full items-center gap-1 text-[10px] font-semibold tracking-wide text-emerald-700 bg-emerald-50 border border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900 px-1.5 py-0.5 rounded-full'
  const content = (
    <>
      <Coins size={10} aria-hidden="true" className="shrink-0" />
      <span className="truncate">{label}</span>
    </>
  )
  return (
    <Hint label={t('assetIncome.chipHint', { assets: names })}>
      {onClick ? (
        <button
          type="button"
          className={`${className} hover:bg-emerald-100 dark:hover:bg-emerald-900/50 transition-colors`}
          onClick={(e) => { e.stopPropagation(); onClick() }}
        >
          {content}
        </button>
      ) : (
        <span className={className}>{content}</span>
      )}
    </Hint>
  )
}

type DraftLink = {
  key: string
  assetId: string
  type: AssetIncomeType
  part: string
  tax: string
  exDate: string
}

let draftKey = 0
const nextKey = () => `link-${++draftKey}`

/** Link a credit to the holdings it pays out for. Linking leaves the credit,
 * its amount and its category as they are. */
export function AssetIncomeLinkDialog({
  transaction,
  open,
  onClose,
}: {
  transaction: Transaction | null
  open: boolean
  onClose: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const queryClient = useQueryClient()
  const id = useId()
  const [drafts, setDrafts] = useState<DraftLink[]>([])

  const { data: holdings } = useQuery({
    queryKey: ['assets'],
    queryFn: () => assetsApi.list(),
    enabled: open,
  })
  const { data: current, isLoading } = useQuery({
    queryKey: ['asset-income-links', transaction?.id],
    queryFn: () => assetsApi.incomeLinks(transaction!.id),
    enabled: open && !!transaction,
  })

  const total = Math.abs(Number(transaction?.amount ?? 0))
  const currency = transaction?.currency ?? 'USD'

  const [loadedFor, setLoadedFor] = useState<string | null>(null)
  const loadKey = open && transaction && current ? `${transaction.id}:${current.links.map((l) => l.income_id).join(',')}` : null
  if (loadKey && loadKey !== loadedFor) {
    setLoadedFor(loadKey)
    setDrafts(
      current!.links.length
        ? current!.links.map((l) => ({
            key: nextKey(),
            assetId: l.asset_id,
            type: l.income_type,
            part: formatAmountInput(Number(l.cash_amount), locale),
            tax: Number(l.tax_withheld) ? formatAmountInput(Number(l.tax_withheld), locale) : '',
            exDate: l.ex_date ?? '',
          }))
        : [{ key: nextKey(), assetId: '', type: 'dividend', part: formatAmountInput(total, locale), tax: '', exDate: '' }],
    )
  }
  if (!open && loadedFor !== null) setLoadedFor(null)

  const options = useMemo(
    () => (holdings ?? []).filter((a) => !a.is_archived).sort((a, b) => (a.ticker || a.name).localeCompare(b.ticker || b.name)),
    [holdings],
  )
  const byId = useMemo(() => new Map((holdings ?? []).map((a) => [a.id, a])), [holdings])
  // A holding linked before keeps the currency its payout was recorded in.
  const keptCurrency = useMemo(
    () => new Map((current?.links ?? []).map((l) => [l.asset_id, l.asset_currency])),
    [current],
  )

  const parts = drafts.map((d) => parseAmountInput(d.part, locale))
  const taxes = drafts.map((d) => parseOrZero(d.tax, locale))
  const linked = parts.reduce<number>((sum, p) => sum + (p ?? 0), 0)
  const left = total - linked
  const chosen = drafts.map((d) => d.assetId).filter(Boolean)
  const duplicate = new Set(chosen).size !== chosen.length
  const valid =
    current != null &&
    drafts.length > 0 &&
    drafts.every((d, i) => d.assetId && parts[i] != null && parts[i]! > 0 && taxes[i] != null && taxes[i]! >= 0) &&
    left > -CENT &&
    !duplicate

  const update = (key: string, patch: Partial<DraftLink>) =>
    setDrafts((list) => list.map((d) => (d.key === key ? { ...d, ...patch } : d)))

  const save = useMutation({
    mutationFn: (links: DraftLink[]) =>
      assetsApi.replaceIncomeLinks(
        transaction!.id,
        links.map((d) => ({
          asset_id: d.assetId,
          income_type: d.type,
          cash_amount: toMoney(parseAmountInput(d.part, locale)!),
          tax_withheld: toMoney(parseOrZero(d.tax, locale)!),
          ex_date: d.exDate || null,
        })),
      ),
    onSuccess: (_data, links) => {
      invalidateFinancialQueries(queryClient)
      queryClient.invalidateQueries({ queryKey: ['assets'] })
      queryClient.invalidateQueries({ queryKey: ['asset-incomes'] })
      queryClient.invalidateQueries({ queryKey: ['asset-income-links', transaction?.id] })
      toast.success(links.length ? t('assetIncome.linkSaved') : t('assetIncome.unlinked'))
      onClose()
    },
    onError: (e) => toast.error(extractApiError(e, t('common.error'))),
  })

  const category = transaction?.category?.name

  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t('assetIncome.linkTitle')}</DialogTitle>
          {transaction && (
            <DialogDescription>
              {transaction.description} · {formatCurrency(total, currency, locale)}
              {' · '}
              {category ? t('assetIncome.keepsCategory', { category }) : t('assetIncome.keepsNoCategory')}
            </DialogDescription>
          )}
        </DialogHeader>
        {isLoading ? (
          <Skeleton className="h-24 w-full rounded-lg" />
        ) : (
          <div className="space-y-3 min-w-0">
            {drafts.map((d, i) => {
              const holding = byId.get(d.assetId)
              const payoutCurrency = holding ? keptCurrency.get(d.assetId) ?? holding.currency : undefined
              const crossCurrency = payoutCurrency != null && payoutCurrency !== currency
              return (
                <div key={d.key} className="rounded-lg border border-border p-3 space-y-3">
                  <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,11rem)_auto] items-end gap-2">
                    <div className="space-y-1.5 min-w-0">
                      <Label htmlFor={`${id}-${d.key}-asset`}>{t('assetIncome.holding')}</Label>
                      <HoldingPicker
                        id={`${id}-${d.key}-asset`}
                        value={d.assetId}
                        holding={holding}
                        options={options}
                        onChange={(assetId) => update(d.key, { assetId })}
                      />
                    </div>
                    <div className="space-y-1.5 min-w-0">
                      <Label htmlFor={`${id}-${d.key}-type`}>{t('assetIncome.type')}</Label>
                      <IncomeTypeSelect id={`${id}-${d.key}-type`} value={d.type} onChange={(type) => update(d.key, { type })} />
                    </div>
                    {drafts.length > 1 && (
                      <Hint label={t('assetIncome.removeHolding')}>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon"
                          className="h-9 w-9 shrink-0"
                          aria-label={t('assetIncome.removeHolding')}
                          onClick={() => setDrafts((list) => list.filter((x) => x.key !== d.key))}
                        >
                          <X size={14} />
                        </Button>
                      </Hint>
                    )}
                  </div>
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                    <div className="space-y-1.5 min-w-0">
                      <Label htmlFor={`${id}-${d.key}-part`}>{t('assetIncome.part', { currency })}</Label>
                      <Input id={`${id}-${d.key}-part`} inputMode="decimal" value={d.part} onChange={(e) => update(d.key, { part: e.target.value })} />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor={`${id}-${d.key}-tax`}>{t('assetIncome.taxIn', { currency: payoutCurrency ?? currency })}</Label>
                      <Input id={`${id}-${d.key}-tax`} inputMode="decimal" value={d.tax} placeholder="0" onChange={(e) => update(d.key, { tax: e.target.value })} />
                    </div>
                    <div className="space-y-1.5">
                      <Label id={`${id}-${d.key}-ex`}>{t('assetIncome.exDate')}</Label>
                      <DatePickerInput value={d.exDate} onChange={(v) => update(d.key, { exDate: v })} clearable labelledBy={`${id}-${d.key}-ex`} placeholder={t('assetIncome.exDateNone')} />
                    </div>
                  </div>
                  {holding && parts[i] != null && taxes[i] != null && !crossCurrency && (
                    <p className="text-xs text-muted-foreground tabular-nums">
                      {t('assetIncome.grossLine', {
                        gross: formatCurrency(parts[i]! + taxes[i]!, payoutCurrency!, locale),
                        net: formatCurrency(parts[i]!, payoutCurrency!, locale),
                      })}
                    </p>
                  )}
                  {crossCurrency && (
                    <p className="text-xs text-muted-foreground">
                      {t('assetIncome.converted', { from: currency, to: payoutCurrency })}
                    </p>
                  )}
                </div>
              )
            })}
            <div className="flex items-center justify-between gap-3">
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="gap-1"
                onClick={() => setDrafts((list) => [
                  ...list,
                  { key: nextKey(), assetId: '', type: list[0]?.type ?? 'dividend', part: left > CENT ? formatAmountInput(left, locale) : '', tax: '', exDate: '' },
                ])}
              >
                <Plus size={13} />
                {t('assetIncome.addHolding')}
              </Button>
              <span className={`text-xs tabular-nums ${left < -CENT ? 'text-rose-600 dark:text-rose-400' : 'text-muted-foreground'}`}>
                {left < -CENT
                  ? t('assetIncome.overBy', { amount: formatCurrency(-left, currency, locale) })
                  : t('assetIncome.left', { amount: formatCurrency(Math.max(left, 0), currency, locale) })}
              </span>
            </div>
            {duplicate && <p className="text-xs text-rose-600 dark:text-rose-400">{t('assetIncome.duplicate')}</p>}
          </div>
        )}
        <DialogFooter className="gap-2 sm:justify-between">
          {current && current.links.length > 0 ? (
            <Button variant="outline" onClick={() => save.mutate([])} disabled={save.isPending}>
              {t('assetIncome.unlink')}
            </Button>
          ) : <span />}
          <div className="flex gap-2">
            <Button variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
            <Button onClick={() => save.mutate(drafts)} disabled={!valid || save.isPending || isLoading}>
              {t('common.save')}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** A saved credit's links to holdings in the transaction dialog: the entry
 * point on a phone, where the list has no row menu. */
export function TransactionAssetIncomeSection({ transaction }: { transaction: Transaction }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const { data: current } = useQuery({
    queryKey: ['asset-income-links', transaction.id],
    queryFn: () => assetsApi.incomeLinks(transaction.id),
  })
  const links: TransactionAssetLink[] = current
    ? current.links.map((l) => ({ asset_id: l.asset_id, asset_name: l.asset_name, ticker: l.ticker, income_type: l.income_type }))
    : transaction.asset_links ?? []

  return (
    <div className="space-y-2 rounded-lg border border-emerald-200 dark:border-emerald-900 p-3">
      <span className="inline-flex items-center gap-2 text-sm font-medium">
        <Coins size={14} className="text-emerald-600 dark:text-emerald-400" />
        {t('assetIncome.transactionTitle')}
      </span>
      {links.length > 0 ? (
        <div><AssetLinkChip links={links} /></div>
      ) : (
        <p className="text-xs text-muted-foreground">{t('assetIncome.sectionEmpty')}</p>
      )}
      <Button type="button" variant="outline" size="sm" onClick={() => setOpen(true)}>
        {links.length > 0 ? t('assetIncome.editLink') : t('assetIncome.linkAction')}
      </Button>
      <AssetIncomeLinkDialog transaction={transaction} open={open} onClose={() => setOpen(false)} />
    </div>
  )
}
