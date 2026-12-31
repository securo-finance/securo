import { useTranslation } from 'react-i18next'
import { AlertCircle } from 'lucide-react'

import { ReportView } from '@/components/reports/ReportView'
import { Skeleton } from '@/components/ui/skeleton'
import { useDateLocale } from '@/hooks/use-display-locale'
import { usePluginView } from '@/hooks/use-plugin-view'
import { extractApiError } from '@/lib/api-errors'
import type { PluginReportEntry } from '@/lib/library'
import { localized } from '@/lib/localized-text'
import { cn } from '@/lib/utils'

/**
 * A report a plugin adds (ADR 0028): a query Securo adds up, or the plugin's
 * own code run in the plugin runner. Either way it comes back as a view drawn
 * with Securo's components, for the page's period and accounts.
 */
export function PluginReport({
  entry,
  startDate,
  endDate,
  requestedFrom,
  accountIds,
}: {
  entry: PluginReportEntry
  startDate: string | undefined
  endDate: string | undefined
  /** The start the page picked, when the report's two-year limit trimmed it. */
  requestedFrom?: string
  accountIds: string[] | undefined
}) {
  const { t, i18n } = useTranslation()
  const dateLocale = useDateLocale()
  const { report } = entry

  const { data, isLoading, isError, isPlaceholderData, error, refetch, view, hasWidget, empty, periodRefused } = usePluginView(
    entry, 'reports', startDate, endDate, accountIds,
  )
  const trimmed = !!requestedFrom && !!startDate && requestedFrom !== startDate
  const day = (iso: string) =>
    new Date(`${iso}T00:00:00`).toLocaleDateString(dateLocale, { day: 'numeric', month: 'short', year: 'numeric' })

  const failed = (
    <div className="flex items-center justify-between gap-3 bg-rose-50 dark:bg-rose-500/10 border border-rose-200 dark:border-rose-500/30 rounded-lg px-4 py-2.5">
      <div className="flex items-center gap-2.5 min-w-0">
        <AlertCircle size={16} className="shrink-0 text-rose-600 dark:text-rose-400" />
        <span className="text-sm text-rose-900 dark:text-rose-200 truncate">
          {extractApiError(error, t('reports.loadError'))}
        </span>
      </div>
      <button
        type="button"
        onClick={() => refetch()}
        className="shrink-0 text-sm font-semibold text-rose-600 dark:text-rose-400 hover:underline"
      >
        {t('common.retry')}
      </button>
    </div>
  )

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs text-muted-foreground">
        <span>{entry.plugin.description ? localized(entry.plugin.description, i18n.language) : null}</span>
        <span>
          {t('library.fromPlugin', { name: localized(entry.plugin.name, i18n.language) })}
          {report.code && <> · {t('reports.pluginReport.computed')}</>}
        </span>
      </div>

      {trimmed && startDate && endDate && (
        <p className="text-xs text-muted-foreground">
          {t('reports.pluginReport.periodTrimmed', { from: day(startDate), to: day(endDate) })}
        </p>
      )}

      {isLoading ? (
        <div className="space-y-5">
          <Skeleton className="h-20 w-full rounded-xl" />
          <Skeleton className="h-72 w-full rounded-xl" />
        </div>
      ) : periodRefused ? (
        <div className="flex items-center gap-3 bg-rose-50 dark:bg-rose-500/10 border border-rose-200 dark:border-rose-500/30 rounded-lg px-4 py-2.5">
          <AlertCircle size={16} className="shrink-0 text-rose-600 dark:text-rose-400" />
          <span className="text-sm text-rose-900 dark:text-rose-200">
            {t('reports.pluginReport.periodTooLong')}
          </span>
        </div>
      ) : isError && !hasWidget ? (
        failed
      ) : view && !empty ? (
        <>
          {/* What was typed into a widget is only in there, so a refresh that failed doesn't close it. */}
          {isError && failed}
          <div className={cn('transition-opacity', isPlaceholderData && 'opacity-60')} aria-busy={isPlaceholderData}>
            <ReportView view={view} currency={data?.currency ?? 'USD'} name={localized(entry.plugin.title, i18n.language)} />
          </div>
        </>
      ) : (
        <div className="bg-card rounded-xl border border-border shadow-sm">
          <p className="py-16 text-center text-sm text-muted-foreground">{t('reports.noData')}</p>
        </div>
      )}
    </div>
  )
}
