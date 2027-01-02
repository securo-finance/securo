import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom'
import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  type InfiniteData,
} from '@tanstack/react-query'
import { ArrowLeft, Download, Eye, FileCheck2, Loader2, Search, Settings2 } from 'lucide-react'
import { toast } from 'sonner'

import { FiscalStatusBadge, FiscalTestBadge } from '@/components/fiscal-status'
import { SectionCard, Segmented, TH } from '@/components/invoice-ui'
import { PageHeader } from '@/components/page-header'
import { Button } from '@/components/ui/button'
import { DateRangePicker } from '@/components/ui/date-range-picker'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { fiscalDocuments, type FiscalDocumentFilters } from '@/lib/api'
import { pageOf } from '@/lib/fiscal-files'
import { isUnsettled } from '@/lib/fiscal-issue'
import { PERIODS, periodRange, type FiscalPeriod } from '@/lib/fiscal-list'
import { formatCurrency } from '@/lib/format'
import type { FiscalDocument, FiscalDocumentGroup, FiscalEnvironment } from '@/types'

const PAGE = 50
const LOOK_AGAIN = 15_000
const AT = 'fiscalDocuments.list.'

const GROUPS = ['all', 'refused', 'waiting', 'issued', 'cancelled'] as const
const GROUP_LABELS: Record<(typeof GROUPS)[number], string> = {
  all: 'invoices.filter.all',
  refused: `${AT}toFix`,
  waiting: `${AT}waiting`,
  issued: `${AT}issued`,
  cancelled: `${AT}cancelled`,
}
const PERIOD_LABELS: Record<FiscalPeriod, string> = {
  any: `${AT}anyPeriod`,
  month: 'reports.rangeThisMonth',
  lastMonth: 'reports.rangeLastMonth',
  year: 'transactions.filtersBar.datePresets.thisYear',
  custom: 'reports.customRange',
}

type Page = Awaited<ReturnType<typeof fiscalDocuments.list>>

/** Something on its way changes on the server, with nobody touching this page. */
const pollWhileWaiting = (data: InfiniteData<Page> | undefined) =>
  data?.pages.some((page) => page.items.some(isUnsettled)) ? LOOK_AGAIN : false

/**
 * Every fiscal document of the workspace, those that need the person first, and
 * a period's files in one download. The filters live in the address, so going
 * into an invoice and back loses none.
 */
export default function FiscalDocumentsPage() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const { enabled: available, isLoading: checking, isError: unsure } = useFiscalChoices()
  const [params, setParams] = useSearchParams()

  const set = (changes: Record<string, string | null>) =>
    setParams(
      (before) => {
        const next = new URLSearchParams(before)
        for (const [key, value] of Object.entries(changes)) {
          if (value) next.set(key, value)
          else next.delete(key)
        }
        return next
      },
      { replace: true },
    )

  const group = GROUPS.find((each) => each === params.get('status')) ?? 'all'
  const period = PERIODS.find((each) => each === params.get('period')) ?? 'any'
  const picked = params.get('environment')
  const environment: FiscalEnvironment | undefined =
    picked === 'test' || picked === 'production' ? picked : undefined
  const { from, to } = periodRange(period, params.get('from'), params.get('to'))
  const q = params.get('q') ?? ''
  const [typed, setTyped] = useState(q)
  // Searches as the person stops typing.
  useEffect(() => {
    if (typed.trim() === q) return
    const wait = setTimeout(() => set({ q: typed.trim() }), 300)
    return () => clearTimeout(wait)
  })

  const filters: FiscalDocumentFilters = {
    ...(environment && { environment }),
    ...(from && { start: from }),
    ...(to && { end: to }),
    ...(q && { q }),
  }
  const status: { status?: FiscalDocumentGroup } = group === 'all' ? {} : { status: group }

  const facets = useQuery({
    queryKey: ['fiscal-documents', 'facets', filters],
    queryFn: () => fiscalDocuments.facets(filters),
    enabled: available,
    staleTime: 0,
    placeholderData: keepPreviousData,
    refetchInterval: ({ state }) => (state.data?.counts.waiting ? LOOK_AGAIN : false),
  })
  const list = useInfiniteQuery({
    queryKey: ['fiscal-documents', 'list', filters, group],
    queryFn: ({ pageParam }) =>
      fiscalDocuments.list({ ...filters, ...status, limit: PAGE, offset: pageParam }),
    initialPageParam: 0,
    getNextPageParam: (last: Page, pages: Page[]) => {
      const loaded = pages.reduce((sum, page) => sum + page.items.length, 0)
      return last.items.length > 0 && loaded < last.total ? loaded : undefined
    },
    enabled: available,
    staleTime: 0,
    placeholderData: keepPreviousData,
    refetchInterval: ({ state }) => pollWhileWaiting(state.data),
  })

  const download = useMutation({
    mutationFn: () => fiscalDocuments.downloadArchive({ ...filters, ...status }),
    onSuccess: ({ missing }) => {
      if (missing > 0) toast.warning(t(`${AT}filesMissing`, { total: missing }))
    },
    onError: (error) => {
      const detail = (error as { response?: { data?: { detail?: { code?: string } } } }).response
        ?.data?.detail
      toast.error(
        t(
          detail?.code === 'too_many'
            ? `${AT}tooMany`
            : detail?.code === 'nothing_to_download'
              ? 'fiscalDocuments.document.filing'
              : 'fiscalDocuments.document.downloadFailed',
        ),
      )
    },
  })

  if (!checking && !unsure && !available) return <Navigate to="/invoices" replace />

  const counts = facets.data?.counts
  const shown = environment ?? facets.data?.environment
  const kinds = new Set([
    ...(facets.data ? [facets.data.environment, ...facets.data.environments] : []),
  ])
  const documents = [
    // A page fetched while one was issued can bring back one already here.
    ...new Map(list.data?.pages.flatMap((page) => page.items).map((each) => [each.id, each])).values(),
  ]
  const filtered = group !== 'all' || period !== 'any' || !!q
  const withFiles =
    group === 'all' ? (counts?.issued ?? 0) + (counts?.cancelled ?? 0) : counts?.[group]
  const canDownload = group !== 'refused' && group !== 'waiting' && !!withFiles
  const failed = unsure || (list.isError && !list.data)

  return (
    <div>
      <button
        type="button"
        onClick={() => navigate('/invoices')}
        className="mb-3 inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground max-sm:min-h-11"
      >
        <ArrowLeft className="h-3.5 w-3.5 rtl:rotate-180" aria-hidden="true" />
        {t('invoices.backToList')}
      </button>
      <PageHeader
        section={t('invoices.title')}
        title={t('fiscalDocuments.title')}
        action={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              className="max-sm:h-11"
              onClick={() => navigate('/invoices/fiscal-setup')}
            >
              <Settings2 className="me-1.5 size-4" aria-hidden="true" />
              {t('fiscalDocuments.issue.openSetup')}
            </Button>
            <Button
              size="sm"
              className="max-sm:h-11"
              disabled={!canDownload || download.isPending}
              onClick={() => download.mutate()}
            >
              {download.isPending ? (
                <Loader2 className="me-1.5 size-4 motion-safe:animate-spin" aria-hidden="true" />
              ) : (
                <Download className="me-1.5 size-4" aria-hidden="true" />
              )}
              {t(`${AT}${download.isPending ? 'downloading' : 'download'}`)}
            </Button>
          </div>
        }
      />

      {(kinds.size > 1 || shown === 'test') && (
        <div className="mb-4 flex flex-wrap items-center gap-3">
          {kinds.size > 1 && shown && (
            <div role="group" aria-label={t(`${AT}which`)}>
              <Segmented<FiscalEnvironment>
                value={shown}
                onChange={(value) => set({ environment: value })}
                testIdPrefix="fiscal-environment"
                options={[
                  { value: 'production', label: t(`${AT}real`) },
                  { value: 'test', label: t(`${AT}test`) },
                ]}
              />
            </div>
          )}
          {shown === 'test' && <FiscalTestBadge />}
        </div>
      )}

      <div className="mb-3 flex flex-wrap items-center gap-2">
        <SearchBox value={typed} onChange={setTyped} />
        <Select
          value={period}
          onValueChange={(value) =>
            set({ period: value === 'any' ? null : value, from: null, to: null })
          }
        >
          <SelectTrigger
            className="max-sm:h-11! max-sm:w-full sm:w-48"
            aria-label={t('invoices.schedules.field.period')}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {PERIODS.map((each) => (
              <SelectItem key={each} value={each} className="max-sm:min-h-11">
                {t(PERIOD_LABELS[each])}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {period === 'custom' && (
          <DateRangePicker
            from={from ?? ''}
            to={to ?? ''}
            onChange={(first, last) => set({ from: first || null, to: last || null })}
            label={t('reports.customRange')}
            className="h-9 max-sm:h-11 max-sm:w-full"
          />
        )}
      </div>
      <div className="mb-4">
        <Segmented<(typeof GROUPS)[number]>
          value={group}
          onChange={(value) => set({ status: value === 'all' ? null : value })}
          testIdPrefix="fiscal-group"
          options={GROUPS.map((value) => ({
            value,
            label: t(GROUP_LABELS[value]),
            count: counts?.[value],
          }))}
        />
      </div>

      <SectionCard>
        {failed ? (
          <div className="space-y-3 px-5 py-10 text-center">
            <p role="alert" className="text-sm text-muted-foreground">
              {t(`${AT}loadFailed`)}
            </p>
            <Button variant="outline" size="sm" className="max-sm:h-11" onClick={() => void list.refetch()}>
              {t('common.retry')}
            </Button>
          </div>
        ) : !list.data ? (
          <div className="space-y-3 p-5">
            {[0, 1, 2].map((i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : documents.length === 0 ? (
          <div className="px-5 py-14 text-center" data-testid="fiscal-documents-empty">
            <FileCheck2 className="mx-auto h-8 w-8 text-muted-foreground/50" aria-hidden="true" />
            <p className="mx-auto mt-3 max-w-sm text-sm text-muted-foreground">
              {t(filtered ? 'invoices.emptyFiltered' : `${AT}empty`)}
            </p>
            <Button
              size="sm"
              variant="outline"
              className="mt-4 max-sm:h-11"
              onClick={() => {
                if (!filtered) return navigate('/invoices')
                set({ q: null, status: null, period: null, from: null, to: null })
                setTyped('')
              }}
            >
              {t(filtered ? 'transactions.clearFilters' : 'invoices.backToList')}
            </Button>
          </div>
        ) : (
          <>
            <Documents documents={documents} fading={list.isPlaceholderData} />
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
          </>
        )}
      </SectionCard>
    </div>
  )
}

function SearchBox({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const { t } = useTranslation()
  return (
    <div className="relative w-full sm:w-72">
      <Search
        className="pointer-events-none absolute start-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
        aria-hidden="true"
      />
      <Input
        type="search"
        value={value}
        maxLength={100}
        onChange={(event) => onChange(event.target.value)}
        placeholder={t(`${AT}search`)}
        aria-label={t(`${AT}search`)}
        className="h-9 ps-9 max-sm:h-11"
      />
    </div>
  )
}

function Documents({ documents, fading }: { documents: FiscalDocument[]; fading: boolean }) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const day = (iso: string | null) =>
    iso
      ? new Date(iso.length === 10 ? `${iso}T00:00:00` : iso).toLocaleDateString(dateLocale)
      : '—'
  return (
    <div className="overflow-x-auto" aria-busy={fading}>
      <table className="w-full table-fixed sm:table-auto">
        <thead>
          <tr className="border-b border-border">
            <th className={`${TH} ps-4 text-start sm:ps-5`}>{t('invoices.column.client')}</th>
            <th className={`${TH} hidden w-24 text-start sm:table-cell`}>{t('invoices.column.number')}</th>
            <th className={`${TH} hidden w-32 text-start md:table-cell`}>{t(`${AT}competence`)}</th>
            <th className={`${TH} hidden w-32 text-start lg:table-cell`}>{t(`${AT}issuedOn`)}</th>
            <th className={`${TH} w-24 text-end sm:w-32`}>{t('invoices.column.amount')}</th>
            <th className={`${TH} w-28 pe-4 text-end sm:w-36 sm:pe-5`}>{t('invoices.column.state')}</th>
          </tr>
        </thead>
        <tbody>
          {documents.map((each) => {
            const to = each.invoice_id && `/invoices/${each.invoice_id}`
            const page = to && pageOf(each)
            const name = each.customer_name || t('invoices.noClient')
            return (
              <tr
                key={each.id}
                data-testid="fiscal-document-row"
                onClick={() => to && navigate(to)}
                className={
                  to
                    ? 'cursor-pointer border-b border-border transition-colors last:border-0 hover:bg-muted'
                    : 'border-b border-border last:border-0'
                }
              >
                <td className="py-3 pe-2 ps-4 sm:ps-5">
                  <div className="break-words text-sm font-medium text-foreground">
                    {to ? (
                      <Link
                        to={to}
                        onClick={(event) => event.stopPropagation()}
                        className="rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        {name}
                      </Link>
                    ) : (
                      name
                    )}
                  </div>
                  <div className="mt-0.5 break-words text-xs tabular-nums text-muted-foreground sm:hidden">
                    {[each.document_number, day(each.competence_date)].filter(Boolean).join(' · ')}
                  </div>
                </td>
                <td className="hidden py-3 text-xs tabular-nums text-muted-foreground sm:table-cell">
                  {each.document_number ?? '—'}
                </td>
                <td className="hidden py-3 text-xs tabular-nums text-muted-foreground md:table-cell">
                  {day(each.competence_date)}
                </td>
                <td className="hidden py-3 text-xs tabular-nums text-muted-foreground lg:table-cell">
                  {day(each.issued_at)}
                </td>
                <td className="break-words py-3 text-end text-xs font-medium tabular-nums sm:text-sm">
                  {each.total !== null && each.currency
                    ? mask(formatCurrency(Number(each.total), each.currency, locale))
                    : '—'}
                </td>
                <td className="py-3 pe-4 ps-2 text-end sm:pe-5">
                  <div className="flex flex-col-reverse items-end gap-1 sm:flex-row sm:items-center sm:justify-end sm:gap-2">
                    {page && (
                      <Button asChild variant="ghost" size="sm" className="max-sm:-me-3 max-sm:h-11 max-sm:min-w-11 sm:h-7">
                        <Link
                          to={`${to}?document=${page.id}`}
                          onClick={(event) => event.stopPropagation()}
                        >
                          <Eye className="me-1.5 size-4" aria-hidden="true" />
                          {t('fiscalDocuments.files.view')}
                          <span className="sr-only">{each.document_number}</span>
                        </Link>
                      </Button>
                    )}
                    <FiscalStatusBadge status={each.status} />
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
