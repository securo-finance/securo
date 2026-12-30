import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Archive, ArchiveRestore, ArrowLeft, Package, Pencil, Plus, Trash2 } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { FormDialogBody, FormDialogContent } from '@/components/form-dialog'
import { PageHeader } from '@/components/page-header'
import { IconAction, SectionCard, Segmented, TH } from '@/components/invoice-ui'
import { FiscalDocumentSelect } from '@/components/fiscal-document-select'
import { CurrencySelect } from '@/components/currency-select'
import { cn } from '@/lib/utils'
import { formatAmountInput, formatCurrency, localeGroupSizes, localeSeparators } from '@/lib/format'
import { useDisplayLocale, useDisplayLocaleFailed, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { fiscal as fiscalApi, invoices as invoicesApi, products as productsApi, type PricePayload } from '@/lib/api'
import { documentTypes, NO_DOCUMENT } from '@/lib/fiscal-choices'
import { invoiceErrorKey } from '@/lib/invoice-utils'
import { FREQUENCIES } from '@/lib/invoice-schedule-utils'
import { productActions } from '@/lib/product-utils'
import type { InvoiceScheduleFrequency, PriceBilling, Product, ProductKind } from '@/types'

/**
 * The catalog: what this workspace sells, and for how much.
 *
 * Optional by design. A workspace that never opens this page writes
 * invoice lines exactly as before; one that does gets a picker beside
 * every line. Archiving is the way out for a product an invoice names,
 * because the invoice keeps pointing at it.
 */
type Filter = 'active' | 'archived'

export default function ProductsPage() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { canWrite } = useWorkspace()
  const queryClient = useQueryClient()

  const [filter, setFilter] = useState<Filter>('active')
  const [search, setSearch] = useState('')
  const [editing, setEditing] = useState<Product | 'new' | null>(null)

  const { data: list, isLoading } = useQuery({
    queryKey: ['products', filter],
    queryFn: () => productsApi.list({ active: filter === 'active' }),
  })

  const visible = useMemo(() => {
    if (!list) return []
    const q = search.trim().toLowerCase()
    if (!q) return list
    return list.filter(
      (p) => p.name.toLowerCase().includes(q) || (p.description ?? '').toLowerCase().includes(q),
    )
  }, [list, search])

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['products'] })
  }
  const onError = (error: unknown) => {
    const key = invoiceErrorKey(error)
    toast.error(key ? t(key, t('invoices.errors.generic')) : t('invoices.errors.generic'))
  }
  const archiveMutation = useMutation({
    mutationFn: ({ id, active }: { id: string; active: boolean }) => productsApi.update(id, { active }),
    onSuccess: (_, { active }) => {
      toast.success(active ? t('invoices.products.restored') : t('invoices.products.archived'))
      refresh()
    },
    onError,
  })
  const deleteMutation = useMutation({
    mutationFn: (id: string) => productsApi.remove(id),
    onSuccess: () => {
      toast.success(t('invoices.products.deleted'))
      refresh()
    },
    onError,
  })

  const money = (value: string, code: string) => mask(formatCurrency(Number(value), code, locale))
  const priceLabel = (product: Product) => {
    const live = product.prices.filter((p) => p.active)
    if (live.length === 0) return t('invoices.products.noPrice')
    return live
      .map(
        (p) =>
          money(p.unit_price, p.currency) +
          (p.interval ? ` / ${t(`invoices.products.per.${p.interval}`)}` : ''),
      )
      .join(' · ')
  }

  return (
    <div>
      <button
        onClick={() => navigate('/invoices')}
        className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors mb-3"
        data-testid="products-back"
      >
        <ArrowLeft className="h-3.5 w-3.5" />
        {t('invoices.backToList')}
      </button>

      <PageHeader
        section={t('invoices.title')}
        title={t('invoices.products.title')}
        action={
          canWrite ? (
            <Button size="sm" onClick={() => setEditing('new')} data-testid="product-new-button">
              <Plus className="h-4 w-4 me-1.5" />
              {t('invoices.products.new')}
            </Button>
          ) : undefined
        }
      />

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Segmented<Filter>
          value={filter}
          onChange={setFilter}
          testIdPrefix="product-filter"
          options={(['active', 'archived'] as const).map((value) => ({
            value,
            label: t(`invoices.products.filter.${value}`),
          }))}
        />
        <Input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={t('invoices.products.searchPlaceholder')}
          className="h-9 w-full sm:w-64"
          data-testid="product-search"
        />
      </div>

      <SectionCard>
        {isLoading ? (
          <div className="p-5 space-y-3">
            {[0, 1, 2].map((i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : visible.length === 0 ? (
          <div className="px-5 py-14 text-center" data-testid="products-empty">
            <Package className="h-8 w-8 mx-auto text-muted-foreground/50" />
            <p className="mt-3 text-sm text-muted-foreground max-w-sm mx-auto">
              {search
                ? t('invoices.products.noneFound')
                : filter === 'archived'
                  ? t('invoices.products.emptyArchived')
                  : t('invoices.products.empty')}
            </p>
            {!search && filter === 'active' && canWrite && (
              <Button size="sm" className="mt-4" onClick={() => setEditing('new')}>
                <Plus className="h-4 w-4 me-1.5" />
                {t('invoices.products.new')}
              </Button>
            )}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full table-fixed sm:table-auto">
              <thead>
                <tr className="border-b border-border">
                  <th className={`${TH} ps-4 pe-2 text-start sm:ps-5`}>{t('invoices.products.column.name')}</th>
                  <th className={`${TH} text-start w-24 hidden sm:table-cell`}>{t('invoices.products.column.kind')}</th>
                  <th className={`${TH} text-start hidden md:table-cell`}>{t('invoices.products.column.prices')}</th>
                  <th className={`${TH} text-end w-24 hidden lg:table-cell`}>{t('invoices.products.column.invoices')}</th>
                  {canWrite && (
                    <th className={`${TH} pe-4 sm:pe-5 w-28`}>
                      <span className="sr-only">{t('invoices.moreActions')}</span>
                    </th>
                  )}
                </tr>
              </thead>
              <tbody>
                {visible.map((product) => {
                  const actions = productActions(product)
                  return (
                    <tr key={product.id} data-testid="product-row" className="border-b border-border last:border-0">
                      <td className="py-3 ps-4 pe-2 sm:ps-5">
                        <div className="break-words text-sm font-medium text-foreground sm:truncate">{product.name}</div>
                        <div className="break-words text-xs text-muted-foreground sm:truncate">
                          {product.description ?? (product.unit ? t('invoices.products.perUnit', { unit: product.unit }) : '')}
                        </div>
                      </td>
                      <td className="py-3 hidden sm:table-cell text-xs text-muted-foreground">
                        {t(`invoices.products.kind.${product.kind}`)}
                      </td>
                      <td className="py-3 hidden md:table-cell text-xs text-muted-foreground tabular-nums">
                        {priceLabel(product)}
                      </td>
                      <td className="py-3 text-end hidden lg:table-cell text-xs text-muted-foreground tabular-nums">
                        {product.invoice_count}
                      </td>
                      {canWrite && (
                        <td className="py-3 pe-4 sm:pe-5">
                          <div className="flex justify-end gap-1">
                            <IconAction onClick={() => setEditing(product)} label={t('common.edit')}>
                              <Pencil className="h-3.5 w-3.5" />
                            </IconAction>
                            {actions.canArchive && (
                              <IconAction
                                onClick={() => archiveMutation.mutate({ id: product.id, active: false })}
                                label={t('invoices.products.action.archive')}
                              >
                                <Archive className="h-3.5 w-3.5" />
                              </IconAction>
                            )}
                            {actions.canRestore && (
                              <IconAction
                                onClick={() => archiveMutation.mutate({ id: product.id, active: true })}
                                label={t('invoices.products.action.restore')}
                              >
                                <ArchiveRestore className="h-3.5 w-3.5" />
                              </IconAction>
                            )}
                            {actions.canDelete && (
                              <IconAction onClick={() => deleteMutation.mutate(product.id)} label={t('common.delete')}>
                                <Trash2 className="h-3.5 w-3.5" />
                              </IconAction>
                            )}
                          </div>
                        </td>
                      )}
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </SectionCard>

      <ProductDialog
        key={editing === null ? 'closed' : editing === 'new' ? 'new' : editing.id}
        open={editing !== null}
        onOpenChange={(open) => !open && setEditing(null)}
        product={editing === 'new' ? null : editing}
        onSaved={refresh}
      />
    </div>
  )
}

interface PriceRow {
  id: string | null
  currency: string
  unit_price: string
  tax_rate: string
  billing: PriceBilling
  interval: InvoiceScheduleFrequency | ''
  nickname: string
  active: boolean
}

function blankPrice(currency: string): PriceRow {
  return { id: null, currency, unit_price: '', tax_rate: '', billing: 'one_time', interval: '', nickname: '', active: true }
}

/** A lone dot or comma before exactly three digits: a decimal or a group, depending on the format. */
const AMBIGUOUS_MARK = /^\d+[.,]\d{3}$/

/**
 * A typed price or tax rate as the API reads it: "12,50" under pt-BR is
 * "12.5". Null when it isn't a non-negative number written the way the locale
 * writes one. The digits are moved into the string as typed, never through a
 * float, so "9000000000000.005" keeps its last digit (ADR 0008).
 *
 * The shared parser drops every group mark, so "1.234.5" under pt-BR would
 * read as 12345: here every group must have the size the locale writes (the
 * first one 1 to `inner` digits, the next ones `inner`, the last one `last`,
 * as in en-IN's "12,34,567"). A minus sign is refused: prices and tax rates
 * are never below zero, and the server would only answer with a 422.
 *
 * A lone mark before exactly three digits ("1.234", "0.075") reads as a
 * decimal under one format and as a group under the other, and the API used
 * to read the text as typed, dot as decimal. When the mark is the locale's
 * group mark it is refused, instead of saved as a value 1000 times off. When
 * the number-format setting could not be read (`guessed`), the locale is only
 * a fallback, so the locale's decimal mark ("0,075" under pt-BR) is refused
 * the same way.
 */
function decimalText(value: string, locale: string, guessed: boolean): string | null {
  const { group, decimal } = localeSeparators(locale)
  const sizes = localeGroupSizes(locale)
  // Under a space-grouping locale (fr-FR "1 234 567,89") the spaces are the
  // group marks, so they are checked like any other. Elsewhere a space inside
  // the number is refused: "12 34" is two numbers, not 1234.
  let text = value.trim().replace(/[\u200e\u200f\u061c]/g, '')
  if (/\s/.test(group)) text = text.replace(/\s+/g, group)
  else if (/\s/.test(text)) return null
  if (!text || /^[-\u2212]/.test(text)) return null
  if (AMBIGUOUS_MARK.test(text) && (guessed || !text.includes(decimal))) return null
  // "12,5" under en-US: a lone mark before one or two digits is the decimal
  // point (see parseAmountInput). A space is only ever a group mark.
  if (!/\s/.test(group) && !text.includes(decimal)) {
    const pieces = text.split(group)
    if (pieces.length === 2 && /^\d{1,2}$/.test(pieces[1])) text = pieces.join(decimal)
  }
  const decimalIndex = text.lastIndexOf(decimal)
  const integer = decimalIndex >= 0 ? text.slice(0, decimalIndex) : text
  const fraction = decimalIndex >= 0 ? text.slice(decimalIndex + 1) : ''
  const pieces = integer.split(group)
  if (pieces.length > 1) {
    const [first, ...tail] = pieces
    if (!/^\d+$/.test(first) || first.length > sizes.inner) return null
    if (!tail.every((piece, i) => /^\d+$/.test(piece) && piece.length === (i === tail.length - 1 ? sizes.last : sizes.inner))) return null
  }
  const digits = pieces.join('')
  if (!/^\d*$/.test(digits) || !/^\d*$/.test(fraction) || (digits === '' && fraction === '')) return null
  const whole = digits.replace(/^0+(?=\d)/, '') || '0'
  const cents = fraction.replace(/0+$/, '')
  return cents ? `${whole}.${cents}` : whole
}

/** A saved tax rate as the form shows it: "0.075" goes out as "0.0750" when the format is a guess, so it isn't refused. */
function taxRateText(value: number, locale: string, guessed: boolean): string {
  const text = formatAmountInput(value, locale, 4)
  return guessed && AMBIGUOUS_MARK.test(text) ? formatAmountInput(value, locale, 4, 4) : text
}

/** A field holding text that isn't a number. Empty is not invalid: it means unset. */
function fieldInvalid(value: string, locale: string, guessed: boolean): boolean {
  return value.trim() !== '' && decimalText(value, locale, guessed) === null
}

/**
 * A tax rate that isn't a number or is above 100%, which the API refuses. In a
 * multi-price edit the earlier prices are already saved by then, so it is
 * caught here, before the first request. Compared as text, never as a float.
 */
function taxInvalid(value: string, locale: string, guessed: boolean): boolean {
  if (fieldInvalid(value, locale, guessed)) return true
  const rate = decimalText(value, locale, guessed)
  if (rate === null) return false
  const [whole, fraction = ''] = rate.split('.')
  return whole.length > 3 || Number(whole) > 100 || (whole === '100' && fraction !== '')
}

function priceInvalid(row: PriceRow, locale: string, guessed: boolean): boolean {
  return fieldInvalid(row.unit_price, locale, guessed) || taxInvalid(row.tax_rate, locale, guessed)
}

function toPayload(row: PriceRow, locale: string, guessed: boolean): PricePayload {
  return {
    currency: row.currency,
    unit_price: decimalText(row.unit_price, locale, guessed) ?? row.unit_price,
    tax_rate: row.tax_rate.trim() ? (decimalText(row.tax_rate, locale, guessed) ?? row.tax_rate) : null,
    billing: row.billing,
    interval: row.billing === 'recurring' && row.interval ? row.interval : null,
    nickname: row.nickname || null,
  }
}

interface ProductDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Null creates. */
  product: Product | null
  onSaved: () => void
}

/**
 * Prices are written and read in the workspace number format, so the form
 * waits for that setting before it fills its drafts: a format landing after
 * the dialog opened would read "0,075" written under the fallback as 75.
 */
export function ProductDialog(props: ProductDialogProps) {
  const { t } = useTranslation()
  // Only the first load gates the form: a later refetch of the setting going
  // back to pending must not unmount the drafts the user is editing.
  const settled = useDisplayLocaleSettled()
  const [loadedOnce, setLoadedOnce] = useState(settled)
  if (settled && !loadedOnce) setLoadedOnce(true)
  if (props.open && !loadedOnce) {
    return (
      <Dialog open onOpenChange={props.onOpenChange}>
        <FormDialogContent steady className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>{props.product ? t('invoices.products.editTitle') : t('invoices.products.new')}</DialogTitle>
            <DialogDescription>{t('common.loading')}</DialogDescription>
          </DialogHeader>
        </FormDialogContent>
      </Dialog>
    )
  }
  return <ProductDialogForm {...props} />
}

function ProductDialogForm({ open, onOpenChange, product, onSaved }: ProductDialogProps) {
  const { t } = useTranslation()
  // Kept for the life of the drafts: they are written and parsed under one format.
  const displayLocale = useDisplayLocale()
  const [locale] = useState(displayLocale)
  // The setting failed to load, so `locale` is a fallback (see decimalText).
  const formatFailed = useDisplayLocaleFailed()
  const [guessed] = useState(formatFailed)
  const { user } = useAuth()
  const { data: settings } = useQuery({
    queryKey: ['invoice-settings'],
    queryFn: invoicesApi.settings,
    enabled: open,
  })
  const fiscal = useFiscalChoices()
  const showTax = (settings?.tax_fields ?? 'hidden') !== 'hidden'
  const defaultCurrency = user?.preferences?.currency_display ?? 'USD'
  // What this workspace's jurisdiction asks for on a catalog item. A
  // suggestion: the keys below are offered, and any other key can be
  // added by hand, so a Brazilian studio selling to Berlin can carry an
  // HS code beside its NCM.
  const { data: suggested } = useQuery({
    queryKey: ['fiscal', 'product-fields'],
    queryFn: fiscalApi.productFields,
    enabled: open,
  })

  const [name, setName] = useState(product?.name ?? '')
  const [kind, setKind] = useState<ProductKind>(product?.kind ?? 'service')
  const [unit, setUnit] = useState(product?.unit ?? '')
  const [description, setDescription] = useState(product?.description ?? '')
  const [refs, setRefs] = useState<{ key: string; value: string }[]>(() =>
    Object.entries(product?.fiscal_refs ?? {}).map(([key, value]) => ({ key, value })),
  )
  const [documentType, setDocumentType] = useState(product?.fiscal_document_type ?? null)
  const [customKey, setCustomKey] = useState('')
  const [prices, setPrices] = useState<PriceRow[]>(
    product
      ? product.prices.map((p) => ({
          id: p.id,
          currency: p.currency,
          // Shown as the user types it, so an edit reads back the same way.
          unit_price: formatAmountInput(Number(p.unit_price), locale, 2, 2),
          tax_rate: p.tax_rate == null ? '' : taxRateText(Number(p.tax_rate), locale, guessed),
          billing: p.billing,
          interval: p.interval ?? '',
          nickname: p.nickname ?? '',
          active: p.active,
        }))
      : [blankPrice(defaultCurrency)],
  )

  const changeKind = (next: ProductKind) => {
    setKind(next)
    // A document for services says nothing about a product, and the other way round.
    const kept =
      documentType === NO_DOCUMENT ||
      documentTypes(fiscal.issuers, next).some((each) => each.type === documentType)
    if (!kept) setDocumentType(null)
  }

  const updatePrice = (index: number, patch: Partial<PriceRow>) =>
    setPrices(prices.map((row, i) => (i === index ? { ...row, ...patch } : row)))

  const onError = (error: unknown) => {
    const key = invoiceErrorKey(error)
    toast.error(key ? t(key, t('invoices.errors.generic')) : t('invoices.errors.generic'))
  }

  const mutation = useMutation({
    mutationFn: async () => {
      const filled = prices.filter((row) => row.unit_price !== '')
      const fiscal_refs = Object.fromEntries(
        refs.filter((r) => r.key.trim() && r.value.trim()).map((r) => [r.key.trim().toLowerCase(), r.value.trim()]),
      )
      const base = {
        name,
        kind,
        unit: unit || null,
        description: description || null,
        fiscal_refs: Object.keys(fiscal_refs).length ? fiscal_refs : null,
        ...(fiscal.enabled ? { fiscal_document_type: documentType } : {}),
      }
      if (!product) {
        return productsApi.create({ ...base, prices: filled.map((row) => toPayload(row, locale, guessed)) })
      }
      // Product fields, then each price by what happened to it: new rows
      // are added, existing rows updated. Nothing is deleted from here:
      // an existing price the person no longer wants is archived, which
      // is the only outcome the server allows once an invoice was billed
      // at it, and the same outcome either way keeps the dialog honest.
      let saved = await productsApi.update(product.id, base)
      for (const row of prices) {
        if (row.id) {
          // A cleared amount on an existing price is not a change to it.
          const patch = row.unit_price === '' ? {} : toPayload(row, locale, guessed)
          saved = await productsApi.updatePrice(product.id, row.id, { ...patch, active: row.active })
        } else if (row.unit_price !== '') {
          saved = await productsApi.addPrice(product.id, toPayload(row, locale, guessed))
        }
      }
      return saved
    },
    onSuccess: () => {
      toast.success(product ? t('invoices.products.saved') : t('invoices.products.created'))
      onOpenChange(false)
      onSaved()
    },
    onError: (error) => {
      onError(error)
      // The edit path is several requests, and the ones before the
      // failure have committed. Closing on the server's state means a
      // retry starts from what is really there, instead of adding the
      // same new price twice.
      if (product) {
        onSaved()
        onOpenChange(false)
      }
    },
  })

  const ready =
    name.trim().length > 0 &&
    prices.every((row) => !priceInvalid(row, locale, guessed) && (row.billing !== 'recurring' || row.interval !== '' || row.unit_price === ''))

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <FormDialogContent steady className="sm:max-w-2xl">
        <DialogHeader className="shrink-0">
          <DialogTitle>{product ? t('invoices.products.editTitle') : t('invoices.products.new')}</DialogTitle>
          <DialogDescription>{t('invoices.products.newDescription')}</DialogDescription>
        </DialogHeader>

        {/* The body scrolls and the footer stays: on a phone the fields
            are taller than the screen, and Save has to stay reachable. */}
        <FormDialogBody data-testid="product-dialog-body">
          <div className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_9rem_8rem] gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="product-name">{t('invoices.products.field.name')}</Label>
              <Input id="product-name" data-testid="product-name-input" value={name} onChange={(e) => setName(e.target.value)} placeholder={t('invoices.products.field.namePlaceholder')} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="product-kind">{t('invoices.products.field.kind')}</Label>
              <Select value={kind} onValueChange={(v) => changeKind(v as ProductKind)}>
                <SelectTrigger id="product-kind" className="w-full min-w-0" data-testid="product-kind-select"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {(['service', 'product'] as const).map((value) => (
                    <SelectItem key={value} value={value}>{t(`invoices.products.kind.${value}`)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="product-unit">{t('invoices.field.unit')}</Label>
              <Input id="product-unit" data-testid="product-unit-input" value={unit} onChange={(e) => setUnit(e.target.value)} placeholder={t('invoices.field.unitPlaceholder')} maxLength={20} />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="product-description">{t('invoices.products.field.description')}</Label>
            <Input id="product-description" data-testid="product-description-input" value={description} onChange={(e) => setDescription(e.target.value)} />
          </div>

          <FiscalDocumentSelect
            id="product-fiscal-document"
            kind={kind}
            value={documentType}
            onChange={setDocumentType}
          />

          {/* Fiscal references. The keys the jurisdiction suggests for
              this kind are offered as fields; anything else is added by
              key, and an empty value drops the key. With nothing
              suggested the section is one line and an "add" row, so a
              workspace whose country has no pack yet can still carry
              what its documents need. */}
          {(() => {
            const offered = (suggested?.fields ?? []).filter(
              (f) => f.kinds.length === 0 || f.kinds.includes(kind),
            )
            const offeredKeys = new Set(offered.map((f) => f.key))
            const extra = refs.filter((r) => !offeredKeys.has(r.key))
            const valueOf = (key: string) => refs.find((r) => r.key === key)?.value ?? ''
            const setRef = (key: string, value: string) =>
              setRefs((prev) =>
                prev.some((r) => r.key === key)
                  ? prev.map((r) => (r.key === key ? { ...r, value } : r))
                  : [...prev, { key, value }],
              )
            const anyField = offered.length > 0 || extra.length > 0
            return (
              <div className="space-y-2" data-testid="product-fiscal-refs">
                <Label>{t('invoices.products.field.fiscalRefs')}</Label>
                <p className="text-[11px] text-muted-foreground">
                  {anyField
                    ? t('invoices.products.field.fiscalRefsHint')
                    : t('invoices.products.field.fiscalRefsNone')}
                </p>
                <div className={cn('grid grid-cols-2 sm:grid-cols-3 gap-3', !anyField && 'hidden')}>
                  {offered.map((f) => (
                    <div key={f.key} className="space-y-1.5">
                      <Label htmlFor={`ref-${f.key}`} className="text-xs">{t(f.label_key, f.key)}</Label>
                      <Input
                        id={`ref-${f.key}`}
                        data-testid={`product-ref-${f.key}`}
                        className="h-9"
                        value={valueOf(f.key)}
                        onChange={(e) => setRef(f.key, e.target.value)}
                        maxLength={100}
                      />
                    </div>
                  ))}
                  {extra.map((r) => (
                    <div key={r.key} className="space-y-1.5">
                      <Label htmlFor={`ref-${r.key}`} className="text-xs">{t(`fiscal.productField.${r.key}`, r.key)}</Label>
                      <Input
                        id={`ref-${r.key}`}
                        data-testid={`product-ref-${r.key}`}
                        className="h-9"
                        value={r.value}
                        onChange={(e) => setRef(r.key, e.target.value)}
                        maxLength={100}
                      />
                    </div>
                  ))}
                </div>
                <div className="flex items-center gap-2">
                  <Input
                    className="h-8 w-48"
                    placeholder={t('invoices.products.field.customRefKey')}
                    value={customKey}
                    onChange={(e) => setCustomKey(e.target.value)}
                    data-testid="product-ref-custom-key"
                    maxLength={40}
                  />
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={!/^[a-z][a-z0-9_]*$/.test(customKey.trim().toLowerCase()) || refs.some((r) => r.key === customKey.trim().toLowerCase())}
                    onClick={() => {
                      setRef(customKey.trim().toLowerCase(), '')
                      setCustomKey('')
                    }}
                    data-testid="product-ref-add"
                  >
                    <Plus className="h-3.5 w-3.5 me-1" />
                    {t('invoices.products.field.addRef')}
                  </Button>
                </div>
              </div>
            )
          })()}

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <Label>{t('invoices.products.field.prices')}</Label>
              <Button size="sm" variant="ghost" onClick={() => setPrices([...prices, blankPrice(defaultCurrency)])} data-testid="product-add-price">
                <Plus className="h-3.5 w-3.5 me-1" />
                {t('invoices.products.field.addPrice')}
              </Button>
            </div>
            <p className="text-[11px] text-muted-foreground">{t('invoices.products.field.pricesHint')}</p>
            <div className="rounded-lg border border-border divide-y divide-border">
              {prices.map((row, index) => (
                <div key={row.id ?? `new-${index}`} className={cn('grid grid-cols-2 sm:grid-cols-[7rem_minmax(0,1fr)_9rem_8rem_2rem] gap-2 px-3 py-2.5 items-center', !row.active && 'opacity-60')} data-testid="product-price-row">
                  <CurrencySelect id={`price-currency-${index}`} value={row.currency} onChange={(code) => updatePrice(index, { currency: code })} compact />
                  <Input
                    className="h-9 text-end"
                    inputMode="decimal"
                    placeholder={formatAmountInput(0, locale, 2, 2)}
                    value={row.unit_price}
                    onChange={(e) => updatePrice(index, { unit_price: e.target.value })}
                    data-testid={`price-amount-${index}`}
                    aria-label={t('invoices.field.unitPrice')}
                    aria-invalid={fieldInvalid(row.unit_price, locale, guessed) || undefined}
                    aria-describedby={fieldInvalid(row.unit_price, locale, guessed) ? `price-error-${index}` : undefined}
                  />
                  <Select
                    value={row.billing === 'recurring' ? row.interval || 'recurring' : 'one_time'}
                    onValueChange={(v) =>
                      v === 'one_time'
                        ? updatePrice(index, { billing: 'one_time', interval: '' })
                        : updatePrice(index, { billing: 'recurring', interval: v === 'recurring' ? '' : (v as InvoiceScheduleFrequency) })
                    }
                  >
                    <SelectTrigger className="w-full min-w-0" data-testid={`price-billing-${index}`}><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="one_time">{t('invoices.products.billing.one_time')}</SelectItem>
                      {FREQUENCIES.map((f) => (
                        <SelectItem key={f} value={f}>{t('invoices.products.billing.every', { interval: t(`invoices.products.per.${f}`) })}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <Input
                    className="h-9"
                    placeholder={t('invoices.products.field.nickname')}
                    value={row.nickname}
                    onChange={(e) => updatePrice(index, { nickname: e.target.value })}
                    data-testid={`price-nickname-${index}`}
                    aria-label={t('invoices.products.field.nickname')}
                    maxLength={100}
                  />
                  {/* A new row is simply dropped. An existing price is
                      archived instead: invoices may already name it, and
                      the picker stops offering it either way. */}
                  {row.id ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-8 w-8 p-0 text-muted-foreground hover:text-foreground"
                      onClick={() => updatePrice(index, { active: !row.active })}
                      data-testid={`price-${row.active ? 'archive' : 'restore'}-${index}`}
                      aria-label={row.active ? t('invoices.products.action.archive') : t('invoices.products.action.restore')}
                    >
                      {row.active ? <Archive className="h-4 w-4" /> : <ArchiveRestore className="h-4 w-4" />}
                    </Button>
                  ) : (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-8 w-8 p-0 text-muted-foreground hover:text-destructive"
                      onClick={() => setPrices(prices.filter((_, i) => i !== index))}
                      data-testid={`price-remove-${index}`}
                      aria-label={t('common.delete')}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  )}
                  {fieldInvalid(row.unit_price, locale, guessed) && (
                    <p id={`price-error-${index}`} role="alert" className="col-span-2 sm:col-span-5 text-xs text-rose-700 dark:text-rose-400">
                      {t('common.invalidAmount', { example: formatAmountInput(1234.56, locale, 2, 2) })}
                    </p>
                  )}
                  {showTax && (
                    <div className="col-span-2 sm:col-span-5 flex items-center gap-2">
                      <span className="text-[11px] text-muted-foreground">{t('invoices.field.taxRate')}</span>
                      <Input
                        className="h-8 w-20 text-end"
                        inputMode="decimal"
                        placeholder="%"
                        value={row.tax_rate}
                        onChange={(e) => updatePrice(index, { tax_rate: e.target.value })}
                        data-testid={`price-tax-${index}`}
                        aria-label={t('invoices.field.taxRate')}
                        aria-invalid={taxInvalid(row.tax_rate, locale, guessed) || undefined}
                        aria-describedby={taxInvalid(row.tax_rate, locale, guessed) ? `price-tax-error-${index}` : undefined}
                      />
                    </div>
                  )}
                  {showTax && taxInvalid(row.tax_rate, locale, guessed) && (
                    <p id={`price-tax-error-${index}`} role="alert" className="col-span-2 sm:col-span-5 text-xs text-rose-700 dark:text-rose-400">
                      {t('common.invalidAmount', { example: formatAmountInput(7.5, locale, 2) })}
                    </p>
                  )}
                </div>
              ))}
              {prices.length === 0 && (
                <p className="px-3 py-3 text-xs text-muted-foreground">{t('invoices.products.field.noPrices')}</p>
              )}
            </div>
          </div>
        </FormDialogBody>

        <DialogFooter className="shrink-0 gap-2">
          <Button variant="ghost" onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
          <Button onClick={() => mutation.mutate()} disabled={!ready || mutation.isPending} data-testid="product-save">
            {product ? t('common.save') : t('common.create')}
          </Button>
        </DialogFooter>
      </FormDialogContent>
    </Dialog>
  )
}
