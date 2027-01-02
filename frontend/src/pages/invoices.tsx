import { useCallback, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Calendar as CalendarIcon,
  ChevronDown,
  EllipsisVertical,
  FileCheck2,
  Package,
  Plus,
  Receipt,
  Repeat,
  Settings2,
} from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Dialog,
  DialogContent,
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { FiscalStatusIcon, FiscalStatusText } from '@/components/fiscal-status'
import { FormDialogBody, FormDialogContent, FormField } from '@/components/form-dialog'
import { PageHeader } from '@/components/page-header'
import { SectionCard, Segmented, StateBadge, TH } from '@/components/invoice-ui'
import { InvoiceLineEditor } from '@/components/invoice-line-editor'
import { InvoiceInstallmentsEditor } from '@/components/invoice-installments-editor'
import { displayDue, installmentsPayload, installmentsTotal } from '@/lib/installment-utils'
import { localToday } from '@/lib/invoice-schedule-utils'
import { InvoiceLogoField } from '@/components/invoice-logo-field'
import { ClientField } from '@/components/client-field'
import { CurrencySelect } from '@/components/currency-select'
import { FiscalDocumentSelect } from '@/components/fiscal-document-select'
import { cn } from '@/lib/utils'
import { formatAmountInput, formatCurrency, readTypedAmount, toCents } from '@/lib/format'
import {
  useDisplayLocale,
  useDisplayLocaleFailed,
  useDisplayLocaleSettled,
  useDateLocale,
} from '@/hooks/use-display-locale'
import type { AmountNotation } from '@/hooks/use-amount-reader'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { useMediaQuery } from '@/hooks/use-media-query'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { fiscal as fiscalApi, invoices as invoicesApi } from '@/lib/api'
import {
  customFieldDefs,
  displayNumber,
  invoiceErrorKey,
  linesPayload,
  linesTotal,
  AGING_BUCKETS,
} from '@/lib/invoice-utils'
import type {
  InstallmentInput,
  Invoice,
  InvoiceDirection,
  InvoiceLineInput,
  InvoiceTemplate,
  IssuerTaxId,
} from '@/types'

/**
 * Receivables: what is owed, what is late, what landed.
 *
 * Reachable only from a business workspace — the module resolver leaves
 * `invoices` out of a personal one, so nothing here is ever rendered
 * there.
 */

type Filter = 'all' | 'open' | 'overdue' | 'paid' | 'draft' | 'no_document'

const FILTERS: Filter[] = ['all', 'open', 'overdue', 'paid', 'draft']

/** What each filter asks the server. `open` in the filter bar is every state
 *  where money is still expected. */
const FILTER_PARAMS: Record<Filter, Record<string, string>> = {
  all: {},
  open: { state: 'outstanding' },
  overdue: { state: 'overdue' },
  paid: { state: 'paid' },
  draft: { state: 'draft' },
  no_document: { fiscal: 'missing' },
}

const PAGE = 100

/** The filter an address names, or the one the page opens with. */
const filterFrom = (status: string | null): Filter =>
  status && Object.hasOwn(FILTER_PARAMS, status) ? (status as Filter) : 'all'

/** The year an address names, if it is one the API takes; `null` is every year. */
const yearFrom = (value: string | null, fallback: number): number | null => {
  if (value === 'all') return null
  const year = /^\d{4}$/.test(value ?? '') ? Number(value) : fallback
  return year >= 1970 && year <= 2200 ? year : fallback
}

export default function InvoicesPage() {
  const { t } = useTranslation()
  const compact = useMediaQuery('(width < 40rem)')
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { user } = useAuth()
  const { canWrite } = useWorkspace()
  const currency = user?.preferences?.currency_display ?? 'USD'

  // What is on screen is kept in the address, so a refresh or a shared link
  // shows the same list. Only what differs from the defaults is in it.
  const [searchParams, setSearchParams] = useSearchParams()
  const updateParam = (key: 'ledger' | 'year' | 'status', value: string | null) =>
    setSearchParams((previous) => {
      const next = new URLSearchParams(previous)
      if (value === null) next.delete(key)
      else next.set(key, value)
      return next
    }, { replace: true })
  // Which ledger is on screen. A bigger axis than the state filter — the
  // totals above the list change with it — so it sits above the summary
  // rather than among the filters.
  const direction: InvoiceDirection = searchParams.get('ledger') === 'payable' ? 'payable' : 'receivable'
  const setDirection = (next: InvoiceDirection) => updateParam('ledger', next === 'receivable' ? null : next)
  // `null` is "every year". The default is the current one, which is
  // what someone opening the page is almost always asking about.
  const [currentYear] = useState(() => new Date().getFullYear())
  const year = yearFrom(searchParams.get('year'), currentYear)
  const setYear = (next: number | null) =>
    updateParam('year', next === null ? 'all' : next === currentYear ? null : String(next))
  const picked = filterFrom(searchParams.get('status'))
  const setFilter = (next: Filter) => updateParam('status', next === 'all' ? null : next)
  const [createOpen, setCreateOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const { enabled: issuesFiscalDocuments } = useFiscalChoices()

  const { data: settings } = useQuery({
    queryKey: ['invoice-settings'],
    queryFn: invoicesApi.settings,
  })
  const { data: summary, isLoading: summaryLoading } = useQuery({
    queryKey: ['invoice-summary', direction],
    queryFn: () => invoicesApi.summary(direction),
  })
  const { data: facets, isError: facetsFailed } = useQuery({
    queryKey: ['invoice-facets', year, direction],
    queryFn: () => invoicesApi.facets(year ?? undefined, direction),
    // Fiscal documents settle on the server, with nobody touching this page.
    refetchOnMount: ({ state }) => state.data?.counts.no_document == null || 'always',
  })
  // A number only where the workspace issues fiscal documents.
  const withoutDocument = facets?.counts.no_document ?? null
  // Gone with the ledger it was picked in: a bill never has one. Nor does a
  // workspace that issues none, when it opens another one's link. If the counts
  // can't be read there is no such button either, and the list would look empty.
  const filter = picked === 'no_document' && (direction === 'payable' || (withoutDocument === null && (facets || facetsFailed))) ? 'all' : picked
  // What is still owed is owed whatever year it was issued in, so these two
  // filters list every year, as their counts and the summary do.
  const everyYear = filter === 'open' || filter === 'overdue'
  const listYear = everyYear ? null : year
  const list = useInfiniteQuery({
    queryKey: ['invoices', filter, listYear, direction],
    queryFn: ({ pageParam }) =>
      invoicesApi.list({
        direction,
        ...FILTER_PARAMS[filter],
        ...(listYear ? { year: listYear } : {}),
        limit: PAGE,
        offset: pageParam,
      }),
    refetchOnMount: withoutDocument === null || 'always',
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (last.length === PAGE ? pages.length * PAGE : undefined),
  })
  const { isLoading } = list
  const visible = [
    // A page fetched after one was added can bring back one already here.
    ...new Map(list.data?.pages.flat().map((each) => [each.id, each])).values(),
  ]
  const openOtherYears = filter === 'all' && year ? (facets?.open_other_years ?? 0) : 0
  const fiscalPath = withoutDocument === null ? '/invoices/fiscal-setup' : '/invoices/fiscal-documents'

  const money = (value: string | number | null | undefined, code?: string) =>
    mask(formatCurrency(Number(value ?? 0), code ?? currency, locale))

  const showDate = (iso: string) =>
    new Date(`${iso}T00:00:00`).toLocaleDateString(dateLocale)

  const outstanding = Number(summary?.outstanding ?? 0)
  const overdue = Number(summary?.overdue_amount ?? 0)
  const bucketTotal = AGING_BUCKETS.reduce(
    (sum, b) => sum + Number(summary?.buckets[b.key] ?? 0),
    0,
  )
  const newInvoiceAction = canWrite && (
    <Button size="sm" className={compact ? 'min-h-11' : undefined} onClick={() => setCreateOpen(true)} data-testid="invoice-new-button">
      <Plus className="h-4 w-4 me-1.5" />
      {direction === 'payable' ? t('invoices.newPayable') : t('invoices.new')}
    </Button>
  )

  return (
    <div>
      <PageHeader
        section={t('invoices.section')}
        title={t('invoices.title')}
        action={compact ? (
          <div className="flex flex-wrap items-center gap-2">
            {newInvoiceAction}
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="outline" size="icon" className="size-11" aria-label={t('invoices.moreActions')}>
                  <EllipsisVertical size={16} />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {direction === 'receivable' && (
                  <>
                    <DropdownMenuItem className="min-h-11" onSelect={() => navigate('/invoices/products')}>
                      <Package size={16} />
                      {t('invoices.products.title')}
                    </DropdownMenuItem>
                    <DropdownMenuItem className="min-h-11" onSelect={() => navigate('/invoices/schedules')}>
                      <Repeat size={16} />
                      {t('invoices.schedules.title')}
                    </DropdownMenuItem>
                    {issuesFiscalDocuments && (
                      <DropdownMenuItem className="min-h-11" onSelect={() => navigate(fiscalPath)}>
                        <FileCheck2 size={16} />
                        {t('fiscalDocuments.title')}
                      </DropdownMenuItem>
                    )}
                  </>
                )}
                <DropdownMenuItem className="min-h-11" onSelect={() => setSettingsOpen(true)}>
                  <Settings2 size={16} />
                  {t('invoices.settings.title')}
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            {/* Only on the receivable side: an agreement is something we
                bill, and the payable ledger has nothing to emit. */}
            {direction === 'receivable' && (
              <>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => navigate('/invoices/products')}
                  data-testid="invoice-products-button"
                >
                  <Package className="h-4 w-4 me-1.5" />
                  {t('invoices.products.title')}
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => navigate('/invoices/schedules')}
                  data-testid="invoice-schedules-button"
                >
                  <Repeat className="h-4 w-4 me-1.5" />
                  {t('invoices.schedules.title')}
                </Button>
                {issuesFiscalDocuments && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => navigate(fiscalPath)}
                    data-testid="invoice-fiscal-button"
                  >
                    <FileCheck2 className="h-4 w-4 me-1.5" />
                    {t('fiscalDocuments.title')}
                  </Button>
                )}
              </>
            )}
            <Button
              variant="outline"
              size="sm"
              onClick={() => setSettingsOpen(true)}
              data-testid="invoice-settings-button"
            >
              <Settings2 className="h-4 w-4 me-1.5" />
              {t('invoices.settings.title')}
            </Button>
            {newInvoiceAction}
          </div>
        )}
      />

      <div className="mb-4">
        <Segmented<InvoiceDirection>
          value={direction}
          onChange={setDirection}
          testIdPrefix="invoice-direction"
          options={[
            { value: 'receivable', label: t('invoices.direction.receivable') },
            { value: 'payable', label: t('invoices.direction.payable') },
          ]}
        />
      </div>

      {/* One block, in the dashboard's shape: a headline figure with its
          supporting numbers beside it, and the accountant's view of the
          same money to the right. Four identical stat cards say less. */}
      <div className="bg-card rounded-xl border border-border shadow-sm mb-5">
        <div className="grid grid-cols-1 lg:grid-cols-3">
          <div className="lg:col-span-2 px-5 py-4">
            <p className="text-xs font-medium text-muted-foreground mb-0.5">
              {direction === 'payable'
                ? t('invoices.summary.owed')
                : t('invoices.summary.outstanding')}
            </p>
            {summaryLoading ? (
              <Skeleton className="h-10 w-40" />
            ) : (
              <p className="text-4xl font-bold tabular-nums leading-tight text-foreground">
                {money(outstanding)}
              </p>
            )}

            <div className="flex flex-wrap gap-6 mt-4">
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-0.5">
                  {t('invoices.summary.overdue')}
                </p>
                <p
                  className={cn(
                    'text-sm font-bold tabular-nums',
                    overdue > 0 ? 'text-rose-500' : 'text-muted-foreground',
                  )}
                  data-testid="summary-overdue"
                >
                  {money(overdue)}
                  {summary && summary.overdue_count > 0 && (
                    <span className="ms-1.5 font-medium text-muted-foreground">
                      {t('invoices.summary.overdueCount', { count: summary.overdue_count })}
                    </span>
                  )}
                </p>
              </div>
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-0.5">
                  {direction === 'payable'
                    ? t('invoices.summary.paidThisMonth')
                    : t('invoices.summary.receivedThisMonth')}
                </p>
                <p className="text-sm font-bold tabular-nums text-emerald-600" data-testid="summary-received">
                  {money(summary?.received_this_month)}
                </p>
              </div>
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-0.5">
                  {t('invoices.summary.upcoming')}
                </p>
                <p className="text-sm font-bold tabular-nums text-foreground" data-testid="summary-upcoming">
                  {summary?.upcoming.length ?? 0}
                </p>
              </div>
            </div>
          </div>

          <div className="px-5 py-4 border-t border-border lg:border-t-0 lg:border-s">
            <p className="text-xs font-medium text-muted-foreground mb-2">
              {t('invoices.summary.aging')}
            </p>
            {bucketTotal > 0 ? (
              <>
                <div
                  className="flex h-2 w-full overflow-hidden rounded-full bg-muted"
                  data-testid="aging-bar"
                >
                  {AGING_BUCKETS.map((bucket) => {
                    const amount = Number(summary?.buckets[bucket.key] ?? 0)
                    if (amount <= 0) return null
                    return (
                      <div
                        key={bucket.key}
                        className={bucket.tone}
                        style={{ width: `${(amount / bucketTotal) * 100}%` }}
                        title={t(`invoices.bucket.${bucket.key}`)}
                      />
                    )
                  })}
                </div>
                <dl className="mt-3 space-y-1">
                  {AGING_BUCKETS.map((bucket) => {
                    const amount = Number(summary?.buckets[bucket.key] ?? 0)
                    if (amount <= 0) return null
                    return (
                      <div key={bucket.key} className="flex items-center gap-2 text-xs">
                        <span className={cn('h-2 w-2 rounded-full shrink-0', bucket.tone)} />
                        <dt className="text-muted-foreground">
                          {t(`invoices.bucket.${bucket.key}`)}
                        </dt>
                        <dd className="ms-auto tabular-nums font-medium">{money(amount)}</dd>
                      </div>
                    )
                  })}
                </dl>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">{t('invoices.summary.nothingDue')}</p>
            )}
          </div>
        </div>
      </div>

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Segmented<Filter>
          value={filter}
          onChange={setFilter}
          testIdPrefix="invoice-filter"
          options={[
            ...FILTERS.map((value) => ({
              value,
              label: t(`invoices.filter.${value}`),
              count: facets?.counts[value] ?? undefined,
            })),
            ...(withoutDocument === null
              ? []
              : [
                  {
                    value: 'no_document' as const,
                    label: t('fiscalDocuments.list.withoutOne'),
                    count: withoutDocument,
                  },
                ]),
          ]}
        />

        {/* The year sits with the list's own controls, not with the
            summary: it scopes what is listed, and the summary above
            deliberately has no year — an unpaid 2024 invoice is still
            owed today. Open and overdue list every year for the same
            reason, so there it only says so. */}
        <DropdownMenu>
          <DropdownMenuTrigger asChild disabled={everyYear}>
            {/* Same trigger the dashboard uses for its period: a
                dropdown rather than the dashboard's arrows because only
                years that have a document are worth stepping to, and
                arrows would walk into empty ones. */}
            <button
              type="button"
              data-testid="invoice-year-trigger"
              className="inline-flex items-center justify-center gap-2 border border-border rounded-lg px-3 py-1.5 text-sm bg-card text-foreground hover:bg-muted/50 transition-all cursor-pointer min-w-[180px] disabled:cursor-default disabled:bg-transparent disabled:text-muted-foreground"
            >
              <CalendarIcon className="size-3.5 text-muted-foreground" />
              {listYear ? t('invoices.fiscalYear', { year: listYear }) : t('invoices.allYears')}
              {!everyYear && <ChevronDown className="size-3.5 text-muted-foreground ms-auto" />}
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="w-[180px] p-1 bg-card border border-border rounded-xl shadow-md"
          >
            <DropdownMenuItem
              onClick={() => setYear(null)}
              data-testid="invoice-year-all"
              className="text-sm"
            >
              {t('invoices.allYears')}
            </DropdownMenuItem>
            {/* Only years that actually have an invoice. Offering an
                empty year is offering a dead end. */}
            {(facets?.years ?? []).map((option) => (
              <DropdownMenuItem
                key={option}
                onClick={() => setYear(option)}
                data-testid={`invoice-year-${option}`}
                className="text-sm tabular-nums"
              >
                {t('invoices.fiscalYear', { year: option })}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <SectionCard>
        {openOtherYears > 0 && (
          <div
            className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-muted/40 px-4 py-2.5 sm:px-5"
            data-testid="invoice-open-other-years"
          >
            <p className="text-sm text-foreground">
              {t('invoices.openOtherYears', { count: openOtherYears })}
            </p>
            <Button size="sm" variant="outline" className="max-sm:h-11" onClick={() => setYear(null)}>
              {t('invoices.showAllYears')}
            </Button>
          </div>
        )}
        {isLoading ? (
          <div className="p-5 space-y-3">
            {[0, 1, 2].map((i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : visible.length === 0 ? (
          <div className="px-5 py-14 text-center" data-testid="invoices-empty">
            <Receipt className="h-8 w-8 mx-auto text-muted-foreground/50" />
            <p className="mt-3 text-sm text-muted-foreground max-w-sm mx-auto">
              {filter !== 'all'
                ? t('invoices.emptyFiltered')
                : year
                  ? t('invoices.emptyYear', { year: t('invoices.fiscalYear', { year }) })
                  : t('invoices.empty')}
            </p>
            {/* When a year emptied the list, the useful next move is to
                widen it — not to create an invoice in a year nobody is
                looking at. */}
            {filter === 'all' && year && facets && facets.years.length > 0 ? (
              // The notice above already carries the same button.
              openOtherYears === 0 && (
                <Button size="sm" variant="outline" className="mt-4" onClick={() => setYear(null)}>
                  {t('invoices.showAllYears')}
                </Button>
              )
            ) : (
              filter === 'all' &&
              canWrite && (
                <Button size="sm" className="mt-4" onClick={() => setCreateOpen(true)}>
                  <Plus className="h-4 w-4 me-1.5" />
                  {t('invoices.new')}
                </Button>
              )
            )}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full table-fixed sm:table-auto">
              <thead>
                <tr className="border-b border-border">
                  <th className={`${TH} ps-4 sm:ps-5 text-start`}>
                    {direction === 'payable'
                      ? t('invoices.column.supplier')
                      : t('invoices.column.client')}
                  </th>
                  <th className={`${TH} text-start w-24 hidden sm:table-cell`}>
                    {t('invoices.column.number')}
                  </th>
                  <th className={`${TH} text-start w-32 hidden md:table-cell`}>
                    {t('invoices.column.due')}
                  </th>
                  <th className={`${TH} w-20 text-end sm:w-32`}>{t('invoices.column.total')}</th>
                  <th className={`${TH} text-end w-32 hidden sm:table-cell`}>
                    {t('invoices.column.balance')}
                  </th>
                  <th className={`${TH} w-24 pe-4 text-end sm:w-28 sm:pe-5`}>
                    {t('invoices.column.state')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {visible.map((invoice) => (
                  <tr
                    key={invoice.id}
                    onClick={() => navigate(`/invoices/${invoice.id}`)}
                    data-testid="invoice-row"
                    className="border-b border-border last:border-0 hover:bg-muted transition-colors cursor-pointer"
                  >
                    <td className="py-3 ps-4 pe-2 sm:ps-5">
                      <div className="flex items-start gap-1.5 break-words text-sm font-medium text-foreground">
                        {/* A recurring invoice says so with a glyph, not a
                            column: the list is about money, and which
                            agreement it came from is one hop away. */}
                        {invoice.schedule_id && (
                          <Repeat
                            className="h-3.5 w-3.5 shrink-0 text-muted-foreground"
                            aria-label={t('invoices.schedules.recurringInvoice')}
                            data-testid="invoice-row-recurring"
                          />
                        )}
                        {invoice.payee?.name ? <span className="min-w-0">{invoice.payee.name}</span> : (
                          <span className="text-muted-foreground">
                            {direction === 'payable'
                              ? t('invoices.noSupplier')
                              : t('invoices.noClient')}
                          </span>
                        )}
                        {invoice.fiscal_status && <FiscalStatusIcon status={invoice.fiscal_status} />}
                      </div>
                      {/* The number and date fold in here on small screens
                          rather than disappearing with their columns. */}
                      <div className="mt-0.5 break-words text-xs tabular-nums text-muted-foreground sm:hidden">
                        {displayNumber(invoice, settings?.number_prefix) ?? t('invoices.noNumber')}
                        {' · '}
                        {showDate(invoice.due_date)}
                        {invoice.fiscal_status && (
                          <>
                            {' · '}
                            <FiscalStatusText status={invoice.fiscal_status} />
                          </>
                        )}
                      </div>
                    </td>
                    <td className="py-3 text-xs text-muted-foreground tabular-nums hidden sm:table-cell">
                      {displayNumber(invoice, settings?.number_prefix) ?? (
                        <span className="text-muted-foreground/60">{t('invoices.noNumber')}</span>
                      )}
                    </td>
                    <td className="py-3 hidden md:table-cell">
                      <span className="text-xs text-muted-foreground tabular-nums">
                        {showDate(displayDue(invoice))}
                      </span>
                      {invoice.installments.length > 0 && (
                        <span className="ms-1.5 text-[11px] text-muted-foreground/70" data-testid="invoice-row-installments">
                          {t('invoices.installments.count', { count: invoice.installments.length })}
                        </span>
                      )}
                      {invoice.days_overdue > 0 && (
                        <span className="ms-1.5 text-[11px] font-medium text-rose-500">
                          {t('invoices.daysLate', { count: invoice.days_overdue })}
                        </span>
                      )}
                    </td>
                    <td className="break-words py-3 text-end text-xs tabular-nums text-muted-foreground sm:text-sm">
                      {money(invoice.total, invoice.currency)}
                    </td>
                    <td className="py-3 text-end text-xs sm:text-sm font-bold tabular-nums hidden sm:table-cell">
                      {Number(invoice.balance) > 0 ? (
                        money(invoice.balance, invoice.currency)
                      ) : (
                        <span className="text-muted-foreground font-medium">—</span>
                      )}
                    </td>
                    <td className="py-3 pe-4 sm:pe-5 text-end">
                      <StateBadge state={invoice.state} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {list.hasNextPage && (
              <div className="border-t border-border p-3 text-center">
                <Button
                  variant="outline"
                  size="sm"
                  className="max-sm:h-11"
                  disabled={list.isFetchingNextPage}
                  onClick={() => void list.fetchNextPage()}
                >
                  {t(list.isFetchingNextPage ? 'common.loading' : 'accessLog.loadMore')}
                </Button>
              </div>
            )}
          </div>
        )}
      </SectionCard>

      <CreateInvoiceDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        direction={direction}
        onCreated={(invoice) => navigate(`/invoices/${invoice.id}`)}
      />
      {/* Keyed on `open`: the dialog is mounted either way, so without
          this its draft state outlives a Cancel — reopening showed the
          edits back, and Save wrote the change the user had rejected. */}
      <InvoiceSettingsDialog
        key={settingsOpen ? 'open' : 'closed'}
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
      />
    </div>
  )
}

type CreateInvoiceDialogProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Taken from the list rather than asked again: the user already chose
   *  a ledger to be looking at, and asking twice is asking them to repeat
   *  themselves. */
  direction: InvoiceDirection
  onCreated: (invoice: Invoice) => void
}

/**
 * The typed total is read in the workspace number format, so the form waits
 * for that setting before it mounts: a format landing after the dialog opened
 * would read "1.234" typed under the fallback as 1.234 and send it as 1234.
 */
function CreateInvoiceDialog(props: CreateInvoiceDialogProps) {
  const { t } = useTranslation()
  // Only the first load gates the form: a later refetch of the setting going
  // back to pending must not unmount the drafts the user is editing.
  const settled = useDisplayLocaleSettled()
  const [loadedOnce, setLoadedOnce] = useState(settled)
  if (settled && !loadedOnce) setLoadedOnce(true)
  if (!loadedOnce) {
    if (!props.open) return null
    return (
      <Dialog open onOpenChange={props.onOpenChange}>
        <FormDialogContent steady className="sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>
              {props.direction === 'payable' ? t('invoices.newPayable') : t('invoices.new')}
            </DialogTitle>
            <DialogDescription>{t('common.loading')}</DialogDescription>
          </DialogHeader>
        </FormDialogContent>
      </Dialog>
    )
  }
  return <CreateInvoiceDialogForm {...props} />
}

function CreateInvoiceDialogForm({
  open,
  onOpenChange,
  direction,
  onCreated,
}: CreateInvoiceDialogProps) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { data: settings } = useQuery({
    queryKey: ['invoice-settings'],
    queryFn: invoicesApi.settings,
    enabled: open,
  })

  const [payeeId, setPayeeId] = useState<string>('')
  const [total, setTotal] = useState('')
  const [dueDate, setDueDate] = useState('')
  const [notes, setNotes] = useState('')
  const [custom, setCustom] = useState<Record<string, string>>({})
  const [documentType, setDocumentType] = useState<string | null>(null)
  const { enabled: issuesFiscalDocuments } = useFiscalChoices()
  const [lines, setLines] = useState<InvoiceLineInput[]>([])
  // Null is the ordinary invoice: one due date. A list is a schedule.
  const [installments, setInstallments] = useState<InstallmentInput[] | null>(null)
  // The field is text in the reader's own notation ("150,50" in pt-BR), and
  // the API reads a plain decimal: sending what was typed was a 422 (#1915).
  // The format is followed while the field is empty and kept from the first
  // keystroke on, so typed text is always read under the format it was
  // typed in, and a setting that recovers before anything is typed is used.
  const displayLocale = useDisplayLocale()
  // The setting failed to load, so the locale is only a fallback: a total
  // that reads 1000 times apart under the other format is refused, the
  // rest is read. A lookup still pending (a workspace switch resets it) is
  // no answer either.
  const formatSettled = useDisplayLocaleSettled()
  const formatFailed = useDisplayLocaleFailed() || !formatSettled
  const [typedFormat, setTypedFormat] = useState<{ locale: string; guessed: boolean } | null>(null)
  const { locale, guessed } = typedFormat ?? { locale: displayLocale, guessed: formatFailed }
  const changeTotal = (value: string) => {
    setTotal(value)
    if (!value.trim()) setTypedFormat(null)
    else if (!typedFormat) setTypedFormat({ locale: displayLocale, guessed: formatFailed })
  }
  // Rounded to cents once, so the split, the mismatch check and what is
  // sent all read the same figure: "2.255" splits as 1.13 + 1.13, and
  // sending toFixed's "2.25" made the server refuse the schedule.
  const parsedTotal = readTypedAmount(total, locale, guessed)
  const typedTotal = parsedTotal === null ? null : toCents(parsedTotal)
  // Text that is there but cannot be read: a draft would drop it and save
  // no total, so both buttons wait for it to be fixed or cleared.
  const totalUnreadable = !lines.length && total.trim() !== '' && typedTotal === null
  // The lines are text in the same notation ("12,50"), sent as plain
  // decimals; a line that can't be read holds both buttons too.
  // Same rule as the total: the form stays mounted between openings, so the
  // format is followed while there are no lines and kept from the first
  // line on, and a format changed from another tab doesn't re-read them.
  const [linesFormat, setLinesFormat] = useState<{ locale: string; guessed: boolean } | null>(null)
  const lineFormat = linesFormat ?? { locale: displayLocale, guessed: formatFailed }
  const changeLines = (next: InvoiceLineInput[]) => {
    setLines(next)
    if (!next.length) setLinesFormat(null)
    else if (!linesFormat) setLinesFormat({ locale: displayLocale, guessed: formatFailed })
  }
  const readLine = useCallback(
    (value: string) => readTypedAmount(value, lineFormat.locale, lineFormat.guessed),
    [lineFormat.locale, lineFormat.guessed],
  )
  const lineNotation: AmountNotation = { ...lineFormat, read: readLine }
  const linesSum = linesTotal(lines, readLine)
  const sentLines = lines.length ? linesPayload(lines, readLine) : []
  const linesUnreadable = sentLines === null
  const grossTotal = lines.length ? linesSum : typedTotal ?? 0
  // The installment amounts are text in the same notation, under the same
  // rule: followed while there is no schedule, kept once there is one.
  const [scheduleFormat, setScheduleFormat] = useState<{ locale: string; guessed: boolean } | null>(null)
  const installmentFormat = scheduleFormat ?? { locale: displayLocale, guessed: formatFailed }
  const changeInstallments = (next: InstallmentInput[] | null) => {
    setInstallments(next)
    if (next === null) setScheduleFormat(null)
    else if (!scheduleFormat) setScheduleFormat({ locale: displayLocale, guessed: formatFailed })
  }
  const readInstallment = useCallback(
    (value: string) => readTypedAmount(value, installmentFormat.locale, installmentFormat.guessed),
    [installmentFormat.locale, installmentFormat.guessed],
  )
  const installmentNotation: AmountNotation = { ...installmentFormat, read: readInstallment }
  const sentInstallments = installments ? installmentsPayload(installments, readInstallment) : null
  // Any row the editor marks (no date, no amount) holds both buttons too.
  const installmentsUnreadable = installments !== null && sentInstallments === null
  const scheduleOff =
    installments !== null &&
    (installmentsUnreadable || Math.abs(installmentsTotal(installments, readInstallment) - grossTotal) >= 0.005)

  const defs = customFieldDefs(settings?.template)
  const { user } = useAuth()
  // An invoice is denominated in one currency, and it is not necessarily
  // the one this user reads the app in — a freelancer in São Paulo bills
  // a client in New York in USD and is paid into a BRL account. The
  // display preference is only the starting guess.
  const [currencyCode, setCurrencyCode] = useState(
    user?.preferences?.currency_display ?? 'USD',
  )

  const mutation = useMutation({
    mutationFn: (asDraft: boolean) =>
      invoicesApi.create({
        direction,
        as_draft: asDraft,
        payee_id: payeeId || null,
        // Lines are the source of truth once they exist: the server
        // recomputes the total from them and ignores what was typed.
        ...(lines.length
          ? { lines: sentLines ?? [] }
          : typedTotal !== null
            ? { total: typedTotal.toFixed(2) }
            : {}),
        ...(dueDate ? { due_date: dueDate } : {}),
        ...(sentInstallments ? { installments: sentInstallments } : {}),
        currency: currencyCode,
        notes: notes || null,
        ...(Object.keys(custom).length ? { custom_fields: custom } : {}),
        ...(issuesFiscalDocuments && direction === 'receivable' && documentType
          ? { fiscal_document_type: documentType }
          : {}),
      }),
    onSuccess: (invoice) => {
      toast.success(
        invoice.status === 'draft' ? t('invoices.draftSaved') : t('invoices.created'),
      )
      // The dialog owns the mutation, so it owns the invalidation: the
      // parent navigates away and would otherwise leave a stale list
      // behind for whenever the user comes back to it.
      void queryClient.invalidateQueries({ queryKey: ['invoices'] })
      void queryClient.invalidateQueries({ queryKey: ['invoice-summary'] })
      void queryClient.invalidateQueries({ queryKey: ['invoice-facets'] })
      onOpenChange(false)
      setPayeeId('')
      setTotal('')
      setTypedFormat(null)
      setDueDate('')
      setNotes('')
      setCurrencyCode(user?.preferences?.currency_display ?? 'USD')
      setCustom({})
      setDocumentType(null)
      setLines([])
      setLinesFormat(null)
      setInstallments(null)
      setScheduleFormat(null)
      onCreated(invoice)
    },
    onError: (error) => {
      const key = invoiceErrorKey(error)
      toast.error(key ? t(key, t('invoices.errors.generic')) : t('invoices.errors.generic'))
    },
  })

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <FormDialogContent steady className="sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>
            {direction === 'payable' ? t('invoices.newPayable') : t('invoices.new')}
          </DialogTitle>
          {/* Three fields is the whole point under the tracking preset:
              the money is already owed, and the document lives elsewhere. */}
          <DialogDescription>
            {direction === 'payable'
              ? t('invoices.newPayableDescription')
              : t('invoices.newDescription')}
          </DialogDescription>
        </DialogHeader>

        {/* The body scrolls and the footer stays: installments and line items
            outgrow the window, and the buttons have to stay reachable. */}
        <FormDialogBody data-testid="invoice-dialog-body">
          <ClientField
            id="invoice-client"
            label={t(direction === 'payable' ? 'invoices.field.supplier' : 'invoices.field.client')}
            testId="invoice-client-select"
            value={payeeId}
            onChange={setPayeeId}
            documentType={direction === 'receivable' ? documentType : undefined}
            placeholder={t(
              direction === 'payable'
                ? 'invoices.field.supplierPlaceholder'
                : 'invoices.field.clientPlaceholder',
            )}
          />

          {/* One column on a phone: beside the due date, the currency
              select left the amount a few pixels wide at 390px. */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField
              id="invoice-total"
              label={t('invoices.field.total')}
              hint={lines.length ? t('invoices.field.totalFromLines') : ''}
              error={
                totalUnreadable
                  ? t('common.invalidAmount', { example: formatAmountInput(1234.56, locale, 2, 2) })
                  : undefined
              }
            >
              <div className="flex gap-2">
                <Input
                  id="invoice-total"
                  data-testid="invoice-total-input"
                  inputMode="decimal"
                  value={lines.length ? formatAmountInput(linesSum, displayLocale, 2, 2) : total}
                  onChange={(e) => changeTotal(e.target.value)}
                  // Derived once lines exist, so the two can never disagree.
                  disabled={lines.length > 0}
                  placeholder={formatAmountInput(0, displayLocale, 2, 2)}
                  aria-invalid={totalUnreadable || undefined}
                  aria-describedby="invoice-total-note"
                />
                <CurrencySelect
                  id="invoice-currency"
                  value={currencyCode}
                  onChange={setCurrencyCode}
                  className="w-28 shrink-0"
                  compact
                />
              </div>
            </FormField>
            <FormField
              id="invoice-due"
              label={t('invoices.field.dueDate')}
              hint={
                installments
                  ? t('invoices.installments.dueDerived')
                  : t(
                      direction === 'payable'
                        ? 'invoices.field.dueDateHintPayable'
                        : 'invoices.field.dueDateHint',
                      { days: settings?.default_payment_terms_days ?? 30 },
                    )
              }
            >
              <Input
                id="invoice-due"
                data-testid="invoice-due-input"
                type="date"
                value={installments ? installments[installments.length - 1]?.due_date ?? '' : dueDate}
                onChange={(e) => setDueDate(e.target.value)}
                // With a schedule, the due date is the last installment's.
                disabled={installments !== null}
                aria-describedby="invoice-due-note"
              />
            </FormField>
          </div>

          {defs.map((def) => (
            <FormField key={def.key} id={`custom-${def.key}`} label={def.label}>
              <Input
                id={`custom-${def.key}`}
                data-testid={`invoice-custom-${def.key}`}
                value={custom[def.key] ?? ''}
                onChange={(e) => setCustom({ ...custom, [def.key]: e.target.value })}
              />
            </FormField>
          ))}

          <InvoiceLineEditor
            lines={lines}
            onChange={changeLines}
            currency={currencyCode}
            showTax={(settings?.tax_fields ?? 'hidden') !== 'hidden'}
            // Under the document preset the server requires line items,
            // so the editor opens with an empty row rather than letting
            // the user discover the rule from a rejected submit.
            required={settings?.document_required ?? false}
            totalShownAbove
            notation={lineNotation}
          />

          <InvoiceInstallmentsEditor
            value={installments}
            onChange={changeInstallments}
            total={grossTotal}
            currency={currencyCode}
            firstDueDate={dueDate || localToday()}
            notation={installmentNotation}
          />

          <div className="grid grid-cols-1 gap-x-3 gap-y-4 sm:grid-cols-2">
            {direction === 'receivable' && (
              <FiscalDocumentSelect
                id="invoice-fiscal-document"
                value={documentType}
                onChange={setDocumentType}
              />
            )}
            <FormField id="invoice-notes" label={t('invoices.field.notes')} className="sm:only:col-span-2">
              <Input
                id="invoice-notes"
                data-testid="invoice-notes-input"
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
              />
            </FormField>
          </div>
        </FormDialogBody>

        <DialogFooter className="sm:justify-between gap-2">
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <div className="flex gap-2">
            {/* A draft costs nothing to leave lying around: it carries no
                number, counts in no total, and is the only state an
                invoice can still be edited in. Under the tracking preset
                the button is the only way to reach it, since that preset
                opens everything on creation. */}
            <Button
              variant="outline"
              onClick={() => mutation.mutate(true)}
              disabled={totalUnreadable || linesUnreadable || installmentsUnreadable || mutation.isPending}
              data-testid="invoice-save-draft"
            >
              {t('invoices.action.saveDraft')}
            </Button>
            <Button
              onClick={() => mutation.mutate(false)}
              disabled={(lines.length ? linesUnreadable || linesSum <= 0 : typedTotal === null || typedTotal < 0) || scheduleOff || mutation.isPending}
              data-testid="invoice-create-submit"
            >
              {t('common.create')}
            </Button>
          </div>
        </DialogFooter>
      </FormDialogContent>
    </Dialog>
  )
}

function InvoiceSettingsDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { data: settings } = useQuery({
    queryKey: ['invoice-settings'],
    queryFn: invoicesApi.settings,
    enabled: open,
  })

  const [draft, setDraft] = useState<Record<string, unknown>>({})
  const value = <K extends keyof NonNullable<typeof settings>>(key: K) =>
    (draft[key as string] as NonNullable<typeof settings>[K]) ?? settings?.[key]

  const mutation = useMutation({
    mutationFn: () => invoicesApi.updateSettings(draft),
    onSuccess: () => {
      toast.success(t('invoices.settings.saved'))
      void queryClient.invalidateQueries({ queryKey: ['invoice-settings'] })
      setDraft({})
      onOpenChange(false)
    },
  })

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* Capped and scrolled internally, the way every other tall dialog
          in the app is: a modal taller than the viewport pushes its own
          close button off screen, which is how someone ends up trapped
          in it. Header and footer stay put; only the body moves. */}
      <DialogContent className="sm:max-w-3xl flex flex-col max-h-[calc(100dvh-2rem)]">
        <DialogHeader>
          <DialogTitle>{t('invoices.settings.title')}</DialogTitle>
          <DialogDescription>{t('invoices.settings.description')}</DialogDescription>
        </DialogHeader>

        <div className="overflow-y-auto flex-1 -mx-1 px-1 grid gap-x-8 gap-y-5 sm:grid-cols-2">
          <FiscalSettingsRow />

          <div className="space-y-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            {t('invoices.settings.groupBehaviour')}
          </p>
          <div className="space-y-1.5">
            <Label>{t('invoices.settings.preset')}</Label>
            <Select
              value={String(value('preset') ?? 'tracking')}
              onValueChange={(v) => setDraft({ ...draft, preset: v })}
            >
              <SelectTrigger data-testid="invoice-preset-select">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="tracking">{t('invoices.settings.presetTracking')}</SelectItem>
                <SelectItem value="document">{t('invoices.settings.presetDocument')}</SelectItem>
              </SelectContent>
            </Select>
            {/* Says what the choice does, because "tracking vs document"
                means nothing until you know which one issues the paper. */}
            <p className="text-[11px] text-muted-foreground">
              {value('preset') === 'document'
                ? t('invoices.settings.presetDocumentHint')
                : t('invoices.settings.presetTrackingHint')}
            </p>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="settings-prefix">{t('invoices.settings.numberPrefix')}</Label>
              <Input
                id="settings-prefix"
                data-testid="invoice-prefix-input"
                value={String(value('number_prefix') ?? '')}
                onChange={(e) => setDraft({ ...draft, number_prefix: e.target.value })}
                placeholder="FAT-"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="settings-terms">{t('invoices.settings.paymentTerms')}</Label>
              <Input
                id="settings-terms"
                data-testid="invoice-terms-input"
                type="number"
                min={0}
                value={String(value('default_payment_terms_days') ?? 30)}
                onChange={(e) =>
                  setDraft({ ...draft, default_payment_terms_days: Number(e.target.value) })
                }
              />
            </div>
          </div>

          <IssuerSection />
          </div>

          <div className="space-y-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            {t('invoices.settings.groupDocument')}
          </p>
          <div className="space-y-1.5">
            <Label htmlFor="settings-issuer">{t('invoices.settings.issuerName')}</Label>
            <Input
              id="settings-issuer"
              data-testid="invoice-issuer-input"
              value={String(value('issuer_display_name') ?? '')}
              onChange={(e) => setDraft({ ...draft, issuer_display_name: e.target.value })}
            />
          </div>

          <div className="space-y-1.5">
            <Label>{t('invoices.settings.logo')}</Label>
            <InvoiceLogoField
              logoId={settings?.logo_id ?? null}
              onChanged={() => {
                void queryClient.invalidateQueries({ queryKey: ['invoice-settings'] })
              }}
            />
            {/* The freeze rule, said out loud: people expect a logo change
                to be retroactive, and it deliberately is not. */}
            <p className="text-[11px] text-muted-foreground">{t('invoices.settings.logoHint')}</p>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="settings-payment">{t('invoices.settings.paymentDetails')}</Label>
            <Input
              id="settings-payment"
              data-testid="invoice-payment-details-input"
              value={String(value('payment_details') ?? '')}
              onChange={(e) => setDraft({ ...draft, payment_details: e.target.value })}
              placeholder="Pix: …"
            />
            <p className="text-[11px] text-muted-foreground">
              {t('invoices.settings.paymentDetailsHint')}
            </p>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="settings-accent">{t('invoices.settings.accentColor')}</Label>
            <div className="flex items-center gap-2">
              <input
                id="settings-accent"
                type="color"
                data-testid="invoice-accent-input"
                className="h-9 w-12 rounded border bg-transparent p-1"
                value={String(value('accent_color') ?? '#111827')}
                onChange={(e) => setDraft({ ...draft, accent_color: e.target.value })}
              />
              <span className="font-mono text-xs text-muted-foreground">
                {String(value('accent_color') ?? '#111827')}
              </span>
            </div>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="settings-footer">{t('invoices.settings.footerNote')}</Label>
            <Input
              id="settings-footer"
              data-testid="invoice-footer-input"
              value={String(value('footer_note') ?? '')}
              onChange={(e) => setDraft({ ...draft, footer_note: e.target.value })}
            />
          </div>

          </div>

          <div className="sm:col-span-2">
          <LabelSection
            template={(value('template') as InvoiceTemplate | null) ?? null}
            onChange={(template) => setDraft({ ...draft, template })}
          />

          </div>
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <Button
            onClick={() => mutation.mutate()}
            disabled={Object.keys(draft).length === 0 || mutation.isPending}
            data-testid="invoice-settings-save"
          >
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** Where fiscal documents are turned on, for a workspace that can issue them. */
function FiscalSettingsRow() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const { available, choices } = useFiscalChoices()
  if (!available || !choices) return null
  return (
    <div className="flex items-center justify-between gap-3 rounded-lg border border-border px-4 py-3 sm:col-span-2">
      <div className="min-w-0">
        <p className="text-sm font-medium">{t('fiscalDocuments.title')}</p>
        <p className="text-xs text-muted-foreground">
          {t(`fiscalDocuments.choices.${choices.enabled ? 'on' : 'off'}`)}
        </p>
      </div>
      <Button
        variant="outline"
        size="sm"
        className="max-sm:h-11"
        onClick={() => navigate('/invoices/fiscal-setup')}
        data-testid="invoice-settings-fiscal"
      >
        {t('fiscalDocuments.choices.configure')}
      </Button>
    </div>
  )
}

/**
 * The workspace describing itself: what appears as the sender on every
 * document issued from now on.
 *
 * Which fiscal documents are offered comes from the workspace's own
 * jurisdiction pack, so a Brazilian workspace is asked for a CNPJ and a
 * German one for a VAT number without this component knowing either
 * exists. It also never *restricts* the choice — a company can hold a
 * document its country's pack never anticipated.
 */
function IssuerSection() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { data: issuer } = useQuery({ queryKey: ['invoice-issuer'], queryFn: invoicesApi.issuer })
  const { data: kinds } = useQuery({ queryKey: ['tax-id-kinds'], queryFn: fiscalApi.taxIdKinds })

  const [draft, setDraft] = useState<Record<string, string>>({})
  const [docs, setDocs] = useState<IssuerTaxId[] | null>(null)

  const rows = docs ?? issuer?.tax_ids ?? []
  const offered = (kinds?.kinds ?? []).filter((k) => k.offered)

  const mutation = useMutation({
    mutationFn: () =>
      invoicesApi.updateIssuer({
        ...(draft.legal_name !== undefined ? { legal_name: draft.legal_name } : {}),
        ...(draft.address !== undefined ? { address: draft.address } : {}),
        ...(docs ? { tax_ids: docs.filter((d) => d.value.trim()) } : {}),
      }),
    onSuccess: () => {
      toast.success(t('invoices.settings.saved'))
      void queryClient.invalidateQueries({ queryKey: ['invoice-issuer'] })
      setDraft({})
      setDocs(null)
    },
    onError: (error) => {
      const key = invoiceErrorKey(error)
      toast.error(key ? t(key, t('invoices.errors.generic')) : t('invoices.errors.generic'))
    },
  })

  return (
    <div className="border-t pt-4 space-y-3" data-testid="invoice-issuer-section">
      <div>
        <Label>{t('invoices.settings.issuer')}</Label>
        <p className="text-[11px] text-muted-foreground">{t('invoices.settings.issuerHint')}</p>
      </div>

      <Input
        data-testid="issuer-legal-name"
        placeholder={t('invoices.settings.legalName')}
        value={draft.legal_name ?? issuer?.legal_name ?? ''}
        onChange={(e) => setDraft({ ...draft, legal_name: e.target.value })}
      />
      <Input
        data-testid="issuer-address"
        placeholder={t('invoices.settings.addressLabel')}
        value={draft.address ?? issuer?.address ?? ''}
        onChange={(e) => setDraft({ ...draft, address: e.target.value })}
      />

      {offered.map((kind) => {
        const existing = rows.find((r) => r.kind === kind.kind)
        return (
          <Input
            key={kind.kind}
            data-testid={`issuer-tax-${kind.kind}`}
            placeholder={t(kind.label_key, kind.kind.toUpperCase())}
            value={existing?.value ?? ''}
            onChange={(e) => {
              const next = rows.filter((r) => r.kind !== kind.kind)
              if (e.target.value.trim()) next.push({ kind: kind.kind, value: e.target.value })
              setDocs(next)
            }}
          />
        )
      })}

      <Button
        size="sm"
        variant="outline"
        onClick={() => mutation.mutate()}
        disabled={mutation.isPending || (Object.keys(draft).length === 0 && docs === null)}
        data-testid="issuer-save"
      >
        {t('invoices.settings.saveIssuer')}
      </Button>
    </div>
  )
}

/**
 * Renaming what the document calls each field.
 *
 * Only the fields a sender actually renames are offered. The full set is
 * eighteen, and a settings dialog with eighteen text inputs is a wall
 * nobody reads; the rest stay editable through the API for the rare
 * workspace that wants them.
 *
 * Placeholders show the pack for the workspace's language, so an empty
 * box reads as "this is what it will say" rather than as a missing
 * value. Clearing a box returns that label to the pack.
 */
const EDITABLE_LABELS = [
  'invoice',
  'billTo',
  'from',
  'description',
  'quantity',
  'unitPrice',
  'total',
  'paymentDetails',
  'notes',
] as const

function LabelSection({
  template,
  onChange,
}: {
  template: InvoiceTemplate | null
  onChange: (template: InvoiceTemplate) => void
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const labels = template?.labels ?? {}

  const set = (key: string, value: string) => {
    const next = { ...labels }
    // An empty box means "use the default", not "print nothing".
    if (value.trim()) next[key] = value
    else delete next[key]
    onChange({ ...(template ?? {}), labels: next })
  }

  return (
    <div className="border-t pt-4">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        data-testid="invoice-labels-toggle"
        className="flex w-full items-center justify-between text-start"
      >
        <div>
          <Label className="cursor-pointer">{t('invoices.settings.labels')}</Label>
          <p className="text-[11px] text-muted-foreground">
            {t('invoices.settings.labelsHint')}
          </p>
        </div>
        <ChevronDown
          className={cn('h-4 w-4 text-muted-foreground transition-transform', open && 'rotate-180')}
        />
      </button>

      {open && (
        <div className="mt-3 grid gap-2 sm:grid-cols-2">
          {EDITABLE_LABELS.map((key) => (
            <Input
              key={key}
              data-testid={`invoice-label-${key}`}
              value={labels[key] ?? ''}
              placeholder={t(`invoices.label.${key}`)}
              onChange={(e) => set(key, e.target.value)}
            />
          ))}
        </div>
      )}
    </div>
  )
}
