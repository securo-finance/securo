import { useCallback, useContext, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { isAxiosError } from 'axios'
import { CheckIcon, ChevronDownIcon, Coins, Eye, HelpCircle, Link2, Pencil, Plus, RefreshCw, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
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
import { WorkspaceContext } from '@/contexts/workspace-context'
import { assets as assetsApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { getAssetLabel, sortHoldings } from '@/lib/asset-label'
import { formatAmountInput, formatCurrency, formatPercent, parseAmountInput } from '@/lib/format'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { localDateString } from '@/lib/date-utils'
import { cn, normalizeText } from '@/lib/utils'
import { InfoTip, INFO_TIP_TAP_AREA } from '@/components/ui/info-tip'
import { parsePercent, taxForRate } from '@/lib/withholding'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import type {
  Asset,
  AssetIncome,
  AssetIncomeCashBasis,
  AssetIncomeLink,
  AssetIncomeLinkInput,
  AssetIncomeType,
  Transaction,
  TransactionAssetLink,
  TransactionAssetLinks,
} from '@/types'

const ASSET_INCOME_TYPES: AssetIncomeType[] = [
  'dividend',
  'interest_on_equity',
  'interest',
  'distribution',
  'return_of_capital',
  'other',
]

const CENT = 0.005
// The most links one save takes (`AssetIncomeLinksInput.links` on the API).
const MAX_LINKS = 50

// The dialogs keep their header and footer on screen and scroll their body,
// so Save stays reachable with the browser bar or the keyboard open.
const DIALOG_LAYOUT = 'flex flex-col max-h-[calc(100dvh-2rem)] overflow-hidden'
const DIALOG_BODY = 'min-h-0 min-w-0 flex-1 overflow-y-auto -mx-1 px-1'

function toMoney(value: number): string {
  return value.toFixed(2)
}

/** A typed amount as Save sends it, in whole cents, so what is checked is
 * what is saved. */
function toCents<T extends number | null | undefined>(value: T): T {
  return (value == null ? value : Number(toMoney(value))) as T
}

/** An amount typed in the user's format, in cents. */
function parseCents(value: string, locale: string): number | null {
  return toCents(parseAmountInput(value, locale))
}

/** An amount typed in the user's format, in cents, or 0 when the field is empty. */
function parseOrZero(value: string, locale: string): number | null {
  if (!value.trim()) return 0
  return parseCents(value, locale)
}

/** An amount typed in the user's format, in cents, or undefined when the field is empty. */
function parseOptional(value: string, locale: string): number | null | undefined {
  if (!value.trim()) return undefined
  return parseCents(value, locale)
}

/** The tax a field holds: an amount, or a rate ("15%") worked out on `base`,
 * the payout's net or gross as `basis` says. Null when it cannot be read, or
 * when a rate has no amount to work on yet. */
function taxOf(text: string, locale: string, base: number | null, basis: AssetIncomeCashBasis): number | null {
  const rate = parsePercent(text, locale)
  if (rate === undefined) return parseOrZero(text, locale)
  if (rate === null || base == null || base <= 0) return null
  return taxForRate(base, rate, basis)
}

/** Under a tax field holding a rate: the amount it works out to ("15% → 0.05"),
 * so it can be checked against the statement, or why there is none. Only the
 * amount is saved. */
function TaxRateNote({ id, text, tax }: { id: string; text: string; tax: number | null }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const rate = parsePercent(text, locale)
  if (rate === undefined) return null
  if (rate === null) {
    return <p id={id} role="alert" className="text-xs text-destructive">{t('common.invalidAmount', { example: formatAmountInput(1234.56, locale) })}</p>
  }
  return (
    <p id={id} className="text-xs text-muted-foreground tabular-nums">
      {tax == null
        ? t('assetIncome.rateNeedsAmount')
        : t('assetIncome.rateWorksOut', { rate: text.trim(), tax: formatAmountInput(tax, locale, 2, 2) })}
    </p>
  )
}

/** A read that failed, said so with a retry: never shown as an empty result. */
export function LoadFailed({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <div
      role="alert"
      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300"
    >
      <span className="min-w-0">{message}</span>
      <Button type="button" variant="outline" size="sm" className="shrink-0 gap-1" onClick={onRetry}>
        <RefreshCw size={13} aria-hidden="true" />
        {t('common.retry')}
      </Button>
    </div>
  )
}

/**
 * Privacy mode hides money across the app; a form over saved amounts shows
 * them only once the user asks, as the transaction dialog does (#323).
 */
function useHiddenAmounts(hasSaved: boolean) {
  const { privacyMode, MASK } = usePrivacyMode()
  const [revealed, setRevealed] = useState(false)
  const hidden = privacyMode && hasSaved && !revealed
  return { hidden, reveal: () => setRevealed(true), masked: (value: string) => (hidden ? MASK : value) }
}

function RevealAmounts({ onReveal }: { onReveal: () => void }) {
  const { t } = useTranslation()
  return (
    <div className="flex justify-center py-6">
      <Button type="button" variant="outline" className="gap-2" onClick={onReveal}>
        <Eye size={14} aria-hidden="true" />
        {t('privacy.show')}
      </Button>
    </div>
  )
}

/**
 * Whether the user may change data here. The transaction dialog also renders
 * outside a WorkspaceProvider (the dashboard); there nothing is writable.
 */
function useCanWrite(): boolean {
  return useContext(WorkspaceContext)?.canWrite ?? false
}

/** A holding as the link dialog lists it: from the holdings, or from a link
 * whose holding the list no longer has. */
type HoldingOption = {
  id: string
  name: string
  ticker: string | null
  type: string
  isin: string | null
  currency: string
  is_archived: boolean
}

function holdingFromLink(link: AssetIncomeLink): HoldingOption {
  return {
    id: link.asset_id,
    name: link.asset_name,
    ticker: link.ticker,
    type: link.asset_type,
    isin: link.isin,
    currency: link.currency,
    is_archived: link.is_archived,
  }
}

function linkLabel(link: Pick<TransactionAssetLink, 'asset_name' | 'ticker' | 'asset_type' | 'isin'>): string {
  return getAssetLabel({ name: link.asset_name, ticker: link.ticker, type: link.asset_type, isin: link.isin }).primary
}

/** The label a holding goes by, as the holdings list shows it. */
function HoldingName({ holding, archivedMark = true }: { holding: HoldingOption; archivedMark?: boolean }) {
  const { t } = useTranslation()
  const label = getAssetLabel(holding)
  return (
    <span className="flex min-w-0 flex-1 items-baseline gap-1.5">
      <span className="truncate">{label.primary}</span>
      {label.secondary && <span className="truncate text-xs text-muted-foreground">{label.secondary}</span>}
      {archivedMark && holding.is_archived && (
        <span className="shrink-0 rounded border border-border px-1 text-[10px] text-muted-foreground">
          {t('assetIncome.archived')}
        </span>
      )}
    </span>
  )
}

/** A holding, searched by ticker, name or ISIN: a workspace can hold hundreds.
 * Current holdings come first; archived and sold ones follow, marked. */
export function HoldingPicker({
  id,
  ariaLabel,
  value,
  holding,
  options,
  status,
  onChange,
}: {
  id: string
  /** The picker's name where no visible label points at `id`. */
  ariaLabel?: string
  value: string
  /** The chosen holding, also when it is no longer among the options. */
  holding: HoldingOption | undefined
  options: HoldingOption[]
  /** How the read of the holdings went: an empty list while it loads or
   * after it failed is not "no results". */
  status: 'pending' | 'error' | 'success'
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
          aria-label={ariaLabel}
          aria-expanded={open}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault()
              changeOpen(true)
            }
          }}
          className="flex h-9 w-full items-center justify-between gap-2 rounded-md border border-input bg-card px-3 py-2 text-start text-sm shadow-xs transition-[color,box-shadow] hover:bg-muted/50 outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 dark:bg-input/30 dark:hover:bg-input/50"
        >
          {holding ? (
            <HoldingName holding={holding} />
          ) : (
            <span className="min-w-0 flex-1 truncate text-muted-foreground">{t('assetIncome.chooseHolding')}</span>
          )}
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
            <CommandEmpty>
              {status === 'pending'
                ? t('common.loading')
                : status === 'error'
                  ? t('assetIncome.holdingsLoadFailed')
                  : t('common.noResults')}
            </CommandEmpty>
            <CommandGroup>
              {options.map((a) => (
                <CommandItem
                  key={a.id}
                  value={a.id}
                  keywords={[a.ticker ?? '', a.name, a.isin ?? '']}
                  className={cn('cursor-pointer', value === a.id && 'bg-muted')}
                  onSelect={() => {
                    onChange(a.id)
                    changeOpen(false)
                  }}
                >
                  <HoldingName holding={a} />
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

export function IncomeTypeSelect({
  id,
  ariaLabel,
  value,
  onChange,
}: {
  id: string
  /** The select's name where no visible label points at `id`. */
  ariaLabel?: string
  value: AssetIncomeType
  onChange: (value: AssetIncomeType) => void
}) {
  const { t } = useTranslation()
  return (
    <Select value={value} onValueChange={(v) => onChange(v as AssetIncomeType)}>
      <SelectTrigger id={id} aria-label={ariaLabel} className="w-full">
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

/** Whether a credit is the payout before tax or what was left after it. */
export function CashBasisSwitch({
  id,
  label,
  value,
  onChange,
}: {
  id: string
  label?: string
  value: AssetIncomeCashBasis
  onChange: (value: AssetIncomeCashBasis) => void
}) {
  const { t } = useTranslation()
  return (
    <div className="flex items-start gap-3">
      <Switch
        id={id}
        checked={value === 'gross'}
        onCheckedChange={(on) => onChange(on ? 'gross' : 'net')}
        aria-labelledby={`${id}-label`}
      />
      <div className="min-w-0">
        <Label id={`${id}-label`} htmlFor={id}>{label ?? t('assetIncome.grossBasis')}</Label>
        <span className="block text-xs text-muted-foreground">
          {value === 'gross' ? t('assetIncome.grossBasisHint') : t('assetIncome.netBasisHint')}
        </span>
      </div>
    </div>
  )
}

/**
 * Counts the dialog's openings and keeps what it opened with while it animates
 * closed. The body is keyed on both, so every opening starts from its own
 * state instead of whatever the previous one left behind.
 */
function useOpening<T>(
  open: boolean,
  value: T,
): { opening: number; value: T; isCurrent: (opening: number) => boolean } {
  const [state, setState] = useState<{ open: boolean; opening: number; value: T }>({
    open,
    opening: open ? 1 : 0,
    value,
  })
  if (open !== state.open) {
    setState({ open, opening: open ? state.opening + 1 : state.opening, value: open ? value : state.value })
  } else if (open && value !== state.value) {
    setState({ ...state, value })
  }
  // The opening on screen, for work that finishes later: a save that returns
  // after its dialog was dismissed must not close the next opening.
  const current = useRef<number | null>(null)
  const shownOpening = open ? state.opening : null
  useEffect(() => {
    current.current = shownOpening
  }, [shownOpening])
  const isCurrent = useCallback((opening: number) => current.current === opening, [])
  return { opening: state.opening, value: open ? value : state.value, isCurrent }
}

/** Enter or edit a payout on a holding. A payout backed by a credit takes its
 * date and what reached the account from the credit; only the rest changes. */
function AssetIncomeDialog({
  asset,
  income,
  open,
  onClose,
  onSaved,
}: {
  asset: Pick<Asset, 'id' | 'name' | 'ticker' | 'currency' | 'type' | 'isin'>
  income: AssetIncome | null
  open: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const shown = useOpening(open, income)
  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className={cn(DIALOG_LAYOUT, 'sm:max-w-md')}>
        <AssetIncomeForm
          key={`${shown.value?.id ?? 'new'}:${shown.opening}`}
          asset={asset}
          income={shown.value}
          isOpen={() => shown.isCurrent(shown.opening)}
          onClose={onClose}
          onSaved={onSaved}
        />
      </DialogContent>
    </Dialog>
  )
}

function AssetIncomeForm({
  asset,
  income,
  isOpen,
  onClose,
  onSaved,
}: {
  asset: Pick<Asset, 'id' | 'name' | 'ticker' | 'currency' | 'type' | 'isin'>
  income: AssetIncome | null
  /** Whether the opening this form belongs to is still on screen. */
  isOpen: () => boolean
  onClose: () => void
  onSaved: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const id = useId()
  const linked = income?.cash_transaction_id != null
  const basis: AssetIncomeCashBasis = income?.cash_basis ?? 'net'
  // A payout stays in the currency it was recorded in, even after the
  // holding's changes; only a new one takes the holding's. Kept as the form
  // opened: the figures are typed in it, and a new payout sends it so a
  // holding whose currency a sync changed meanwhile refuses them.
  const [payoutCurrency] = useState(() => income?.currency ?? asset.currency)
  // Filled once, from the payout this opening was asked for.
  const [type, setType] = useState<AssetIncomeType>(income?.income_type ?? 'dividend')
  const [gross, setGross] = useState(() => (income ? formatAmountInput(Number(income.amount), locale, 2, 2) : ''))
  const [tax, setTax] = useState(() =>
    income && Number(income.tax_withheld) ? formatAmountInput(Number(income.tax_withheld), locale, 2, 2) : '',
  )
  const [date, setDate] = useState(() => income?.date ?? localDateString())
  const [exDate, setExDate] = useState(income?.ex_date ?? '')
  const [notes, setNotes] = useState(income?.notes ?? '')
  const amounts = useHiddenAmounts(income != null)

  // A linked payout keeps the side its credit fixes: the net when the credit
  // holds what was left after tax, the gross when the tax was posted apart.
  // A rate typed as the tax is worked out on that side.
  let grossValue: number | null
  let netValue: number | null
  let taxValue: number | null
  if (linked && basis === 'net') {
    netValue = Number(income!.net_amount)
    taxValue = taxOf(tax, locale, netValue, 'net')
    grossValue = taxValue != null ? toCents(netValue + taxValue) : null
  } else {
    grossValue = linked ? Number(income!.amount) : parseCents(gross, locale)
    taxValue = taxOf(tax, locale, grossValue, 'gross')
    netValue = grossValue != null && taxValue != null ? toCents(grossValue - taxValue) : null
  }
  const taxTooHigh = grossValue != null && grossValue > 0 && taxValue != null && taxValue >= grossValue
  const valid = grossValue != null && grossValue > 0 && taxValue != null && taxValue >= 0 && !taxTooHigh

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
      return assetsApi.createIncome(asset.id, { ...common, amount: toMoney(grossValue!), date, currency: payoutCurrency })
    },
    onSuccess: () => {
      onSaved()
      toast.success(t('assetIncome.saved'))
      if (isOpen()) onClose()
    },
    onError: (e) => toast.error(extractApiError(e, t('common.error'))),
  })

  return (
    <>
      <DialogHeader className="shrink-0">
        <DialogTitle>
          {income ? t('assetIncome.editTitle') : t('assetIncome.addTitle')} · {getAssetLabel(asset).primary}
        </DialogTitle>
        {linked && (
          <DialogDescription>
            {t(basis === 'gross' ? 'assetIncome.linkedNoteGross' : 'assetIncome.linkedNote', {
              description: income?.cash_description ?? '',
            })}
          </DialogDescription>
        )}
      </DialogHeader>
      {amounts.hidden ? (
        <div className={DIALOG_BODY}><RevealAmounts onReveal={amounts.reveal} /></div>
      ) : (
        <div className={cn(DIALOG_BODY, 'space-y-4')}>
          <div className="space-y-2">
            <Label htmlFor={`${id}-type`}>{t('assetIncome.type')}</Label>
            <IncomeTypeSelect id={`${id}-type`} value={type} onChange={setType} />
          </div>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor={`${id}-gross`}>{t('assetIncome.grossIn', { currency: payoutCurrency })}</Label>
              {linked ? (
                <p id={`${id}-gross`} className="h-9 flex items-center text-sm tabular-nums">
                  {grossValue != null ? formatCurrency(grossValue, payoutCurrency, locale) : '—'}
                </p>
              ) : (
                <Input id={`${id}-gross`} inputMode="decimal" value={gross} onChange={(e) => setGross(e.target.value)} />
              )}
            </div>
            <div className="space-y-2">
              <Label htmlFor={`${id}-tax`}>{t('assetIncome.taxIn', { currency: payoutCurrency })}</Label>
              <Input
                id={`${id}-tax`}
                inputMode="decimal"
                value={tax}
                onChange={(e) => setTax(e.target.value)}
                placeholder={t('assetIncome.taxPlaceholder')}
                aria-invalid={parsePercent(tax, locale) === null || undefined}
                aria-describedby={parsePercent(tax, locale) !== undefined ? `${id}-tax-rate` : undefined}
              />
              <TaxRateNote id={`${id}-tax-rate`} text={tax} tax={taxValue} />
            </div>
          </div>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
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
          {valid && netValue != null && (
            <div className="flex items-center justify-between p-3 rounded-lg border border-border bg-muted/30">
              <span className="text-xs font-medium text-muted-foreground">{t('assetIncome.net')}</span>
              <span className="text-sm font-bold tabular-nums">{formatCurrency(netValue, payoutCurrency, locale)}</span>
            </div>
          )}
          {taxTooHigh && <p className="text-xs text-rose-600 dark:text-rose-400">{t('assetIncome.taxTooHigh')}</p>}
        </div>
      )}
      <DialogFooter className="shrink-0 gap-2">
        <Button variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
        <Button onClick={() => save.mutate()} disabled={!valid || save.isPending || amounts.hidden}>{t('common.save')}</Button>
      </DialogFooter>
    </>
  )
}

/** A holding's payouts, under its ledger: what it received, rows, add, edit and delete. */
export function AssetIncomeSection({
  asset,
  canWrite,
  mask,
}: {
  asset: Asset
  canWrite: boolean
  mask: (v: string) => string
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const queryClient = useQueryClient()
  const [editing, setEditing] = useState<AssetIncome | 'new' | null>(null)
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['asset-incomes', asset.id],
    queryFn: () => assetsApi.incomes(asset.id),
  })
  // A read that failed is not an empty list: a background refetch that fails
  // keeps the rows it already has.
  const failed = isError && !data

  // A payout changes what its credit's chip and link dialog show, and the
  // holding's return and yield.
  const refresh = () => invalidateFinancialQueries(queryClient)

  const remove = useMutation({
    mutationFn: (incomeId: string) => assetsApi.deleteIncome(incomeId),
    onSuccess: () => {
      refresh()
      toast.success(t('assetIncome.deleted'))
    },
    onError: (e) => toast.error(extractApiError(e, t('common.error'))),
  })

  const rows = data?.items ?? []
  if (!isLoading && !failed && rows.length === 0 && !canWrite) return null

  return (
    <div className="border-t border-border bg-muted/10 px-4 py-4 space-y-3" data-testid="asset-income-section">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider">
            {t('assetIncome.sectionTitle')}
          </p>
          {data?.received_net != null && (
            <p className="text-xs text-muted-foreground tabular-nums">
              {t('assetIncome.received', {
                net: mask(formatCurrency(Number(data.received_net), data.currency, locale)),
                gross: mask(formatCurrency(Number(data.received_gross ?? data.received_net), data.currency, locale)),
              })}
            </p>
          )}
          {asset.yield_on_cost != null && (
            <p className="flex items-center gap-1 text-xs text-muted-foreground tabular-nums">
              {t('assetIncome.yieldOnCost', { value: mask(formatPercent(asset.yield_on_cost, locale)) })}
              <InfoTip label={t('assetIncome.yieldOnCostHelp')}>
                <button
                  type="button"
                  aria-label={t('assetIncome.yieldOnCostHelp')}
                  className={cn('inline-flex rounded-sm transition-colors hover:text-foreground', INFO_TIP_TAP_AREA)}
                >
                  <HelpCircle size={12} aria-hidden="true" />
                </button>
              </InfoTip>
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
      ) : failed ? (
        <LoadFailed message={t('assetIncome.incomeLoadFailed')} onRetry={() => void refetch()} />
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
              {!row.is_received && (
                <Hint label={t('assetIncome.notReceivedHint')}>
                  <span className="shrink-0 rounded border border-border px-1.5 text-[10px] font-medium text-muted-foreground">
                    {t('assetIncome.notReceived')}
                  </span>
                </Hint>
              )}
              {row.cash_transaction_id && (
                <Hint label={t('assetIncome.linkedHint', { description: row.cash_description ?? '' })}>
                  <span className="text-muted-foreground shrink-0" role="img" aria-label={t('assetIncome.linkedHint', { description: row.cash_description ?? '' })}>
                    <Link2 size={12} />
                  </span>
                </Hint>
              )}
              <span
                className={cn(
                  'text-xs font-semibold tabular-nums',
                  row.is_received ? 'text-emerald-700 dark:text-emerald-400' : 'text-muted-foreground',
                )}
              >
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
        asset: linkLabel(links[0]),
      })
    : t('assetIncome.chipMany', { count: links.length })
  const names = links.map(linkLabel).join(', ')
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
  /** The credit's part, in the credit's currency. */
  part: string
  tax: string
  exDate: string
  basis: AssetIncomeCashBasis
  /** The part in the payout's currency, as the broker states it; empty to
   * convert at the credit date's rate. */
  converted: string
  /** The payout currency the first of the tax and the stated amount was
   * typed in, kept for both: Save sends it, so a holding whose currency
   * changed since is refused rather than read in the new one. */
  enteredIn?: string
}

let draftKey = 0
const nextKey = () => `link-${++draftKey}`

function blankDraft(fields: Pick<DraftLink, 'type' | 'part' | 'basis'>): DraftLink {
  return { key: nextKey(), assetId: '', tax: '', exDate: '', converted: '', ...fields }
}

/** Link a credit to the holdings it pays out for. Linking leaves the credit,
 * its amount and its category as they are. A viewer reads the links. */
export function AssetIncomeLinkDialog({
  transaction,
  open,
  onClose,
}: {
  transaction: Transaction | null
  open: boolean
  onClose: () => void
}) {
  const shown = useOpening(open, transaction)
  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className={cn(DIALOG_LAYOUT, 'sm:max-w-2xl')}>
        {shown.value ? (
          <AssetIncomeLinkForm
            key={`${shown.value.id}:${shown.opening}`}
            transaction={shown.value}
            isOpen={() => shown.isCurrent(shown.opening)}
            onClose={onClose}
          />
        ) : (
          <DialogHeader className="shrink-0">
            <DialogTitle>{'\u00a0'}</DialogTitle>
          </DialogHeader>
        )}
      </DialogContent>
    </Dialog>
  )
}

function AssetIncomeLinkForm({
  transaction,
  isOpen,
  onClose,
}: {
  /** The row the dialog was opened from: only its description and category
   * show; the amount and currency come from the links read. */
  transaction: Transaction
  /** Whether the opening this form belongs to is still on screen. */
  isOpen: () => boolean
  onClose: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const queryClient = useQueryClient()
  const canWrite = useCanWrite()
  const id = useId()
  // Only links read after this opening (or after a save found them changed)
  // fill the rows: a cached copy can be from before an edit made on the holding.
  const [readAfter, setReadAfter] = useState(() => Date.now())

  // The credit's amount is saved: privacy mode hides it and its parts.
  const amounts = useHiddenAmounts(true)
  const holdingsQuery = useQuery({
    queryKey: ['assets', 'archived'],
    queryFn: () => assetsApi.list(true),
    enabled: canWrite,
  })
  const holdings = holdingsQuery.data
  const holdingsStatus = holdings ? 'success' : holdingsQuery.isError ? 'error' : 'pending'
  const linksQuery = useQuery({
    queryKey: ['asset-income-links', transaction.id],
    queryFn: () => assetsApi.incomeLinks(transaction.id),
    refetchOnMount: 'always',
  })
  const fresh =
    linksQuery.isSuccess && !linksQuery.isFetching && linksQuery.dataUpdatedAt >= readAfter
      ? linksQuery.data
      : undefined

  // The links as this opening first read them. The form works from this copy
  // until it closes: a background refetch (window focus, another mutation on
  // the page) must neither wipe what the user is typing nor, if it fails,
  // hide the form behind the load error.
  const [snapshot, setSnapshot] = useState<TransactionAssetLinks | null>(null)
  const failed = snapshot === null && linksQuery.isError
  const [drafts, setDrafts] = useState<DraftLink[] | null>(null)
  // The credit as the server has it now; the row the dialog was opened from
  // can be from before an edit.
  const total = snapshot ? Math.abs(Number(snapshot.amount)) : Math.abs(Number(transaction.amount ?? 0))
  const currency = snapshot?.currency ?? transaction.currency ?? 'USD'
  if (fresh && snapshot === null) {
    setSnapshot(fresh)
    setDrafts(
      fresh.links.length
        ? fresh.links.map((l) => ({
            key: nextKey(),
            assetId: l.asset_id,
            type: l.income_type,
            part: formatAmountInput(Number(l.cash_amount), locale, 2, 2),
            tax: Number(l.tax_withheld) ? formatAmountInput(Number(l.tax_withheld), locale, 2, 2) : '',
            exDate: l.ex_date ?? '',
            basis: l.cash_basis,
            converted: '',
          }))
        : [blankDraft({ type: 'dividend', part: formatAmountInput(Math.abs(Number(fresh.amount)), locale, 2, 2), basis: 'net' })],
    )
  }

  // What this credit was linked to when the dialog opened, by holding.
  const kept = useMemo(() => new Map((snapshot?.links ?? []).map((l) => [l.asset_id, l])), [snapshot])
  const byId = useMemo(() => {
    const map = new Map<string, HoldingOption>()
    for (const l of snapshot?.links ?? []) map.set(l.asset_id, holdingFromLink(l))
    for (const a of holdings ?? []) map.set(a.id, a)
    return map
  }, [holdings, snapshot])
  const options = useMemo(
    () => sortHoldings([...byId.values()]),
    [byId],
  )

  const list = drafts ?? []
  const rows = list.map((d) => {
    const link = kept.get(d.assetId)
    const holding = byId.get(d.assetId)
    // Figures already typed stay in the currency they were typed in, so a
    // refresh never relabels them; otherwise a kept link stays in the
    // currency its payout was recorded in, and a new one takes its holding's.
    const payoutCurrency = d.enteredIn ?? link?.currency ?? holding?.currency
    const crossCurrency = payoutCurrency != null && payoutCurrency.toUpperCase() !== currency.toUpperCase()
    const part = parseCents(d.part, locale)
    const stated = crossCurrency ? parseOptional(d.converted, locale) : undefined
    // The part in the payout's currency: the same figure without a
    // conversion, the one stated, or the recorded one a kept link keeps
    // while its part and basis stay as they were.
    const unchanged =
      link != null && part != null && Math.abs(part - Number(link.cash_amount)) < CENT && d.basis === link.cash_basis
    let inPayout: number | null
    if (!crossCurrency) inPayout = part
    else if (stated !== undefined) inPayout = stated
    else if (unchanged) inPayout = Number(link!.converted_part)
    else inPayout = null
    // A rate typed as the tax is worked out on the part in the payout's
    // currency, the net or the gross as the basis says.
    const tax = taxOf(d.tax, locale, inPayout, d.basis)
    const gross = inPayout == null || tax == null ? null : d.basis === 'gross' ? inPayout : toCents(inPayout + tax)
    const net = inPayout == null || tax == null ? null : d.basis === 'gross' ? toCents(inPayout - tax) : inPayout
    const taxTooHigh = gross != null && tax != null && tax > 0 && tax >= gross
    const statedValid = stated === undefined || (stated != null && stated > 0)
    return { d, link, holding, payoutCurrency, crossCurrency, part, tax, stated, gross, net, taxTooHigh, statedValid }
  })
  // In whole cents: summed as floats, large parts lose the last cent.
  const linkedCents = rows.reduce<number>((sum, r) => sum + Math.round((r.part ?? 0) * 100), 0)
  const left = (Math.round(total * 100) - linkedCents) / 100
  const chosen = list.map((d) => d.assetId).filter(Boolean)
  const duplicate = new Set(chosen).size !== chosen.length
  const valid =
    canWrite &&
    snapshot != null &&
    rows.length > 0 &&
    rows.every(
      (r) => r.d.assetId && r.part != null && r.part > 0 && r.tax != null && r.tax >= 0 && r.statedValid && !r.taxTooHigh,
    ) &&
    left > -CENT &&
    !duplicate &&
    rows.length <= MAX_LINKS

  const update = (key: string, patch: Partial<DraftLink>) =>
    setDrafts((items) => (items ?? []).map((d) => (d.key === key ? { ...d, ...patch } : d)))
  // The tax and the stated amount are in the payout's currency: a holding
  // paid in another one starts them over. The part is the credit's and stays.
  const payoutCurrencyOf = (assetId: string) =>
    (kept.get(assetId)?.currency ?? byId.get(assetId)?.currency ?? currency).toUpperCase()
  // Compared with the currency the figures were typed in, which a refresh
  // may no longer give the old holding.
  const chooseHolding = (d: DraftLink, assetId: string) =>
    update(
      d.key,
      payoutCurrencyOf(assetId) === (d.enteredIn ?? payoutCurrencyOf(d.assetId)).toUpperCase()
        ? { assetId }
        : { assetId, tax: '', converted: '', enteredIn: undefined },
    )
  const removeDraft = (key: string) => setDrafts((items) => (items ?? []).filter((x) => x.key !== key))

  const save = useMutation({
    mutationFn: (links: AssetIncomeLinkInput[]) =>
      assetsApi.replaceIncomeLinks(transaction.id, links, snapshot?.version),
    onSuccess: (_data, links) => {
      invalidateFinancialQueries(queryClient)
      toast.success(links.length ? t('assetIncome.linkSaved') : t('assetIncome.unlinked'))
      if (isOpen()) onClose()
    },
    onError: (e) => {
      toast.error(extractApiError(e, t('common.error')))
      // The links or the holding's currency changed since this form read
      // them: show the current ones, for the user to review and save again.
      if (isAxiosError(e) && e.response?.status === 409 && isOpen()) {
        setSnapshot(null)
        setDrafts(null)
        setReadAfter(Date.now())
        void linksQuery.refetch()
        void holdingsQuery.refetch()
      }
    },
  })

  const payload = (): AssetIncomeLinkInput[] =>
    rows.map((r) => ({
      asset_id: r.d.assetId,
      income_type: r.d.type,
      cash_amount: toMoney(r.part!),
      tax_withheld: toMoney(r.tax!),
      ex_date: r.d.exDate || null,
      cash_basis: r.d.basis,
      ...(r.stated != null ? { converted_part: toMoney(r.stated) } : {}),
      // The currency the tax and the stated amount were typed in.
      ...(r.payoutCurrency ? { currency: r.payoutCurrency } : {}),
    }))

  const category = transaction.category?.name

  let body: ReactNode
  if (amounts.hidden) {
    body = <RevealAmounts onReveal={amounts.reveal} />
  } else if (failed) {
    body = (
      <div role="alert" className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
        {t('assetIncome.linksLoadFailed')}
      </div>
    )
  } else if (!snapshot || drafts === null) {
    body = <Skeleton className="h-24 w-full rounded-lg" data-testid="asset-income-links-loading" />
  } else if (!canWrite) {
    body = snapshot.links.length ? (
      <ul className="space-y-2">
        {snapshot.links.map((l) => (
          <li key={l.income_id} className="rounded-lg border border-border p-3 space-y-1">
            <div className="flex min-w-0 items-center gap-2 text-sm">
              <HoldingName holding={holdingFromLink(l)} />
              <span className="shrink-0 text-xs text-muted-foreground">{t(`assetIncome.types.${l.income_type}`)}</span>
            </div>
            <p className="text-xs text-muted-foreground tabular-nums">
              {formatCurrency(Number(l.cash_amount), currency, locale)}
              {' · '}
              {t('assetIncome.grossLine', {
                gross: formatCurrency(Number(l.amount), l.currency, locale),
                net: formatCurrency(Number(l.net_amount), l.currency, locale),
              })}
            </p>
          </li>
        ))}
      </ul>
    ) : (
      <p className="text-sm text-muted-foreground">{t('assetIncome.notLinked')}</p>
    )
  } else {
    body = (
      <div className="space-y-3">
        {holdingsStatus === 'error' && (
          <LoadFailed message={t('assetIncome.holdingsLoadFailed')} onRetry={() => void holdingsQuery.refetch()} />
        )}
        {rows.map((r) => {
          const { d } = r
          return (
            <div key={d.key} className="rounded-lg border border-border p-3 space-y-3">
              <div className="grid grid-cols-1 items-end gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,11rem)_auto]">
                <div className="space-y-1.5 min-w-0">
                  <Label htmlFor={`${id}-${d.key}-asset`}>{t('assetIncome.holding')}</Label>
                  <HoldingPicker
                    id={`${id}-${d.key}-asset`}
                    value={d.assetId}
                    holding={r.holding}
                    options={options}
                    status={holdingsStatus}
                    onChange={(assetId) => chooseHolding(d, assetId)}
                  />
                </div>
                <div className="space-y-1.5 min-w-0">
                  <Label htmlFor={`${id}-${d.key}-type`}>{t('assetIncome.type')}</Label>
                  <IncomeTypeSelect id={`${id}-${d.key}-type`} value={d.type} onChange={(type) => update(d.key, { type })} />
                </div>
                {list.length > 1 && (
                  <div className="hidden sm:block">
                    <Hint label={t('assetIncome.removeHolding')}>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="h-9 w-9 shrink-0"
                        aria-label={t('assetIncome.removeHolding')}
                        onClick={() => removeDraft(d.key)}
                      >
                        <X size={14} />
                      </Button>
                    </Hint>
                  </div>
                )}
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <div className="space-y-1.5 min-w-0">
                  <Label htmlFor={`${id}-${d.key}-part`}>{t('assetIncome.part', { currency })}</Label>
                  <Input id={`${id}-${d.key}-part`} inputMode="decimal" value={d.part} onChange={(e) => update(d.key, { part: e.target.value })} />
                </div>
                <div className="space-y-1.5 min-w-0">
                  <Label htmlFor={`${id}-${d.key}-tax`}>{t('assetIncome.taxIn', { currency: r.payoutCurrency ?? currency })}</Label>
                  <Input
                    id={`${id}-${d.key}-tax`}
                    inputMode="decimal"
                    value={d.tax}
                    placeholder={t('assetIncome.taxPlaceholder')}
                    aria-invalid={parsePercent(d.tax, locale) === null || undefined}
                    aria-describedby={parsePercent(d.tax, locale) !== undefined ? `${id}-${d.key}-tax-rate` : undefined}
                    onChange={(e) => update(d.key, { tax: e.target.value, enteredIn: d.enteredIn ?? payoutCurrencyOf(d.assetId) })}
                  />
                  <TaxRateNote id={`${id}-${d.key}-tax-rate`} text={d.tax} tax={r.tax} />
                </div>
                <div className="space-y-1.5 min-w-0">
                  <Label id={`${id}-${d.key}-ex`}>{t('assetIncome.exDate')}</Label>
                  <DatePickerInput value={d.exDate} onChange={(v) => update(d.key, { exDate: v })} clearable labelledBy={`${id}-${d.key}-ex`} placeholder={t('assetIncome.exDateNone')} />
                </div>
              </div>
              {r.crossCurrency && (
                <div className="space-y-1.5 sm:max-w-[calc((100%-1rem)/3)]">
                  <Label htmlFor={`${id}-${d.key}-converted`}>{t('assetIncome.convertedPart', { currency: r.payoutCurrency })}</Label>
                  <Input
                    id={`${id}-${d.key}-converted`}
                    inputMode="decimal"
                    value={d.converted}
                    // A kept link shows the figure it keeps while the field stays empty.
                    placeholder={
                      r.link && r.stated === undefined && r.gross != null && r.link.converted_part
                        ? formatAmountInput(Number(r.link.converted_part), locale, 2, 2)
                        : undefined
                    }
                    aria-describedby={`${id}-${d.key}-converted-hint`}
                    onChange={(e) => update(d.key, { converted: e.target.value, enteredIn: d.enteredIn ?? payoutCurrencyOf(d.assetId) })}
                  />
                </div>
              )}
              <CashBasisSwitch
                id={`${id}-${d.key}-basis`}
                value={d.basis}
                onChange={(basis) => update(d.key, { basis })}
              />
              {r.gross != null && r.net != null && !r.taxTooHigh && r.payoutCurrency && (
                <p className="text-xs text-muted-foreground tabular-nums">
                  {t('assetIncome.grossLine', {
                    gross: formatCurrency(r.gross, r.payoutCurrency, locale),
                    net: formatCurrency(r.net, r.payoutCurrency, locale),
                  })}
                </p>
              )}
              {r.taxTooHigh && <p className="text-xs text-rose-600 dark:text-rose-400">{t('assetIncome.taxTooHigh')}</p>}
              {r.crossCurrency && (
                <p id={`${id}-${d.key}-converted-hint`} className="text-xs text-muted-foreground">
                  {r.stated !== undefined
                    ? t('assetIncome.convertedStated', { from: currency, to: r.payoutCurrency })
                    : r.gross != null
                      ? t('assetIncome.convertedKept', { to: r.payoutCurrency })
                      : t('assetIncome.converted', { from: currency, to: r.payoutCurrency })}
                </p>
              )}
              {list.length > 1 && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="w-full gap-1 sm:hidden"
                  onClick={() => removeDraft(d.key)}
                >
                  <X size={14} aria-hidden="true" />
                  {t('assetIncome.removeHolding')}
                </Button>
              )}
            </div>
          )
        })}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="gap-1"
              disabled={list.length >= MAX_LINKS}
              onClick={() => setDrafts((items) => [
                ...(items ?? []),
                blankDraft({
                  type: items?.[0]?.type ?? 'dividend',
                  part: left > CENT ? formatAmountInput(left, locale, 2, 2) : '',
                  basis: items?.[0]?.basis ?? 'net',
                }),
              ])}
            >
              <Plus size={13} />
              {t('assetIncome.addHolding')}
            </Button>
            {list.length >= MAX_LINKS && (
              <span className="text-xs text-muted-foreground">{t('assetIncome.maxHoldings', { max: MAX_LINKS })}</span>
            )}
          </div>
          <span className={`text-xs tabular-nums ${left < -CENT ? 'text-rose-600 dark:text-rose-400' : 'text-muted-foreground'}`}>
            {left < -CENT
              ? t('assetIncome.overBy', { amount: formatCurrency(-left, currency, locale) })
              : t('assetIncome.left', { amount: formatCurrency(Math.max(left, 0), currency, locale) })}
          </span>
        </div>
        {duplicate && <p className="text-xs text-rose-600 dark:text-rose-400">{t('assetIncome.duplicate')}</p>}
      </div>
    )
  }

  const editable = canWrite && snapshot != null && drafts !== null && !amounts.hidden

  return (
    <>
      <DialogHeader className="shrink-0">
        <DialogTitle>{canWrite ? t('assetIncome.linkTitle') : t('assetIncome.viewTitle')}</DialogTitle>
        <DialogDescription>
          {transaction.description} · {amounts.masked(formatCurrency(total, currency, locale))}
          {canWrite && (
            <>
              {' · '}
              {category ? t('assetIncome.keepsCategory', { category }) : t('assetIncome.keepsNoCategory')}
            </>
          )}
        </DialogDescription>
      </DialogHeader>
      <div className={DIALOG_BODY}>{body}</div>
      <DialogFooter className="shrink-0 gap-2 sm:justify-between">
        {editable && snapshot && snapshot.links.length > 0 ? (
          <Button variant="outline" onClick={() => save.mutate([])} disabled={save.isPending}>
            {t('assetIncome.unlink')}
          </Button>
        ) : <span />}
        <div className="flex gap-2">
          <Button variant="outline" onClick={onClose}>{editable ? t('common.cancel') : t('common.close')}</Button>
          {editable && (
            <Button onClick={() => save.mutate(payload())} disabled={!valid || save.isPending}>
              {t('common.save')}
            </Button>
          )}
        </div>
      </DialogFooter>
    </>
  )
}

/** A saved credit's links to holdings in the transaction dialog: the entry
 * point on a phone, where the list has no row menu. */
export function TransactionAssetIncomeSection({ transaction }: { transaction: Transaction }) {
  const { t } = useTranslation()
  const canWrite = useCanWrite()
  const [open, setOpen] = useState(false)
  const { data: current } = useQuery({
    queryKey: ['asset-income-links', transaction.id],
    queryFn: () => assetsApi.incomeLinks(transaction.id),
  })
  const links: TransactionAssetLink[] = current
    ? current.links.map((l) => ({
        asset_id: l.asset_id,
        asset_name: l.asset_name,
        ticker: l.ticker,
        asset_type: l.asset_type,
        isin: l.isin,
        income_type: l.income_type,
      }))
    : transaction.asset_links ?? []

  // A viewer sees the links a credit has, and nothing to do with one without.
  if (!canWrite && links.length === 0) return null

  return (
    <div className="space-y-2 rounded-lg border border-emerald-200 dark:border-emerald-900 p-3">
      <span className="inline-flex items-center gap-2 text-sm font-medium">
        <Coins size={14} className="text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
        {t('assetIncome.transactionTitle')}
      </span>
      {links.length > 0 ? (
        <div><AssetLinkChip links={links} /></div>
      ) : (
        <p className="text-xs text-muted-foreground">{t('assetIncome.sectionEmpty')}</p>
      )}
      {canWrite && (
        <>
          <Button type="button" variant="outline" size="sm" onClick={() => setOpen(true)}>
            {links.length > 0 ? t('assetIncome.editLink') : t('assetIncome.linkAction')}
          </Button>
          <AssetIncomeLinkDialog transaction={transaction} open={open} onClose={() => setOpen(false)} />
        </>
      )}
    </div>
  )
}
